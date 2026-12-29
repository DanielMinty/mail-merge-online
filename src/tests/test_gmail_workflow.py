"""End-to-end batch checks against a local Gmail-style compose fixture."""
import base64
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from playwright.sync_api import sync_playwright
from playwright.sync_api import expect

from mail_providers import GMAIL_URL, validate_provider_url
from draft_attachments import upload_attachments, verify_attachments
from merge_core import Attachment, Ledger, MergeError, Message, Sheet, campaign_key, merge, read_attachments
from owa_browser import Cancelled, calibrate, ensure_recipient_fields, prepare_message, run_batch, submit_message, verify_message

PHOTO_DATA = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9Y9ZP2kAAAAASUVORK5CYII='


def spec(selector):
    return {"selector": selector, "frames": []}


PROFILE = {"provider": "gmail", "new": spec("#compose-new"), "to": spec("input[name=to]"),
           "cc": spec("input[name=cc]"), "to_area": spec("#to-row"), "cc_area": spec("#cc-row"),
           "show_cc": spec("#show-cc"), "expand_recipients": spec("#expand-recipients"),
           "subject": spec("input[name=subjectbox]"), "body": spec("#body"), "send": spec("#send")}
MESSAGES = (Message(2, "alex@example.com", ("jamie@example.com", "manager@example.com"), "Hello Alex", "Hi Alex,\n\nThanks,\nSender"),
            Message(3, "taylor@example.com", (), "Hello Taylor", "Hi Taylor,\n\nThanks,\nSender"))
FIXTURE = '''
<button id="compose-new">Compose</button>
<section id="compose" hidden>
  <button id="expand-recipients" hidden>Recipients</button>
  <div id="addresses">
    <div id="to-row"><span class="chips"></span><input name="to" aria-label="To recipients"></div>
    <button id="show-cc">Cc</button>
    <div id="cc-row" hidden><span class="chips"></span><input name="cc" aria-label="Cc recipients"></div>
  </div>
  <input name="subjectbox" aria-label="Subject">
  <div id="body" contenteditable="true" role="textbox" aria-label="Message Body"></div>
  <div id="send" role="button" tabindex="0" data-tooltip="Send (Ctrl-Enter)">Send</div>
</section>
<script>
  const get = id => document.getElementById(id);
  window.sent = [];
  get('compose-new').onclick = () => {
    get('compose').hidden = false; get('addresses').hidden = false;
    get('expand-recipients').hidden = true; get('cc-row').hidden = true;
    document.querySelectorAll('.chips').forEach(e => e.replaceChildren());
    document.querySelectorAll('input').forEach(e => e.value = '');
    get('body').replaceChildren();
  };
  get('show-cc').onclick = () => get('cc-row').hidden = false;
  get('body').onfocus = () => { get('addresses').hidden = true; get('expand-recipients').hidden = false; };
  document.querySelector('[name=subjectbox]').onfocus = get('body').onfocus;
  get('expand-recipients').onclick = () => { get('addresses').hidden = false; get('expand-recipients').hidden = true; };
  document.querySelectorAll('#addresses input').forEach(input => {
    const commit = () => {
      if(!input.value.trim()) return;
      const chip = document.createElement('span');
      chip.setAttribute('data-hovercard-id', input.value.trim());
      chip.textContent = 'Resolved contact name';
      input.parentElement.querySelector('.chips').append(chip);
      input.value = '';
    };
    input.onkeydown = event => { if(event.key === 'Tab') commit(); };
    input.onblur = commit;
  });
  get('send').onclick = () => {
    const addresses = row => Array.from(get(row).querySelectorAll('[data-hovercard-id]')).map(e => e.getAttribute('data-hovercard-id'));
    window.sent.push({to:addresses('to-row'),cc:addresses('cc-row'),subject:document.querySelector('[name=subjectbox]').value,body:get('body').innerText,html:get('body').innerHTML});
    get('compose').hidden = true;
  };
</script>
'''


class GmailWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.playwright = sync_playwright().start()
        cls.browser = cls.playwright.chromium.launch(headless=True)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()

    def setUp(self):
        self.context = self.browser.new_context()
        self.addCleanup(self.context.close)
        self.context.route("**/*", lambda route: route.abort())
        self.context.route('https://example.org/*.png', lambda route: route.fulfill(
            content_type='image/png', body=base64.b64decode(PHOTO_DATA)))
        self.page = self.context.new_page()
        self.page.set_content(FIXTURE)
        self.stop = threading.Event()
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.ledger = Ledger(Path(self.temporary.name) / "history.sqlite3")
        self.addCleanup(self.ledger.close)

    def test_gmail_draft_resolves_chips_and_reopens_collapsed_rows(self):
        prepare_message(self.page, PROFILE, MESSAGES[0], self.stop)
        verify_message(self.page, PROFILE, MESSAGES[0])
        self.assertEqual(self.page.evaluate('window.sent'), [])
        self.assertTrue(self.page.locator('#addresses').is_visible())

    def test_small_gmail_composer_reveals_send_without_submitting(self):
        self.page.set_viewport_size({"width": 800, "height": 480})
        self.page.add_style_tag(content="""
            #compose { max-height: 400px; overflow: auto; }
            #body { min-height: 650px; }
        """)
        prepare_message(self.page, PROFILE, MESSAGES[0], self.stop)
        expect(self.page.locator("#send")).to_be_in_viewport(ratio=1)
        self.assertEqual(self.page.evaluate("window.sent"), [])

    def add_attachment_controls(self, outlook=False):
        self.page.evaluate("""outlook => {
            const attach = document.createElement('button');
            attach.textContent = outlook ? 'Attach file' : 'Attach files';
            const picker = Object.assign(document.createElement('input'), {
                type: 'file', multiple: !outlook, hidden: true,
            });
            const browse = document.createElement('button');
            browse.textContent = 'Browse this computer';
            browse.hidden = true;
            const cards = document.createElement('div');
            cards.id = 'attachments';
            get('compose').append(attach, picker, browse, cards);
            get('compose-new').addEventListener('click', () => cards.replaceChildren());
            attach.onclick = () => outlook ? browse.hidden = false : picker.click();
            browse.onclick = () => { browse.hidden = true; picker.click(); };
            picker.onchange = () => {
                for (const file of picker.files) {
                    const card = document.createElement('div');
                    card.className = outlook ? '' : 'dL';
                    if (outlook) card.dataset.testid = 'attachment-item';
                    const name = document.createElement('button');
                    name.title = file.name;
                    name.textContent = file.name;
                    card.append(name);
                    const progress = document.createElement('progress');
                    progress.textContent = 'Uploading';
                    progress.max = 100;
                    progress.value = 0;
                    card.append(progress);
                    cards.append(card);
                    file.text().then(contents => {
                        setTimeout(() => {
                            card.dataset.contents = contents;
                            progress.value = 100;
                        }, 300);
                    });
                }
                picker.value = '';
            };
            get('send').addEventListener('click', () => {
                window.sent.at(-1).attachments = [...cards.children].map(card =>
                    [card.firstElementChild.title, card.dataset.contents]);
            });
        }""", outlook)

    def test_gmail_uploads_shared_files_before_each_send(self):
        self.add_attachment_controls()
        attach = (Attachment("Outreach brief.pdf", b"frozen PDF bytes"),
                  Attachment("Détails.txt", b"details"))
        messages = tuple(replace(message, attachments=attach) for message in MESSAGES)
        reviews = []
        run_batch(self.page, PROFILE, messages, "attached", self.ledger, self.stop,
                  lambda title, review, kind: reviews.append(review) or True, lambda _: None, delay=0)
        self.assertIn("attachments", reviews[0])
        self.assertEqual([message["attachments"] for message in self.page.evaluate("window.sent")],
                         [[["Outreach brief.pdf", "frozen PDF bytes"], ["Détails.txt", "details"]]] * 2)

    def test_gmail_waits_for_completed_upload_token_on_a_split_filename(self):
        self.page.evaluate("""() => {
            const draft = get('compose');
            draft.setAttribute('role', 'dialog');
            const picker = Object.assign(document.createElement('input'), {
                type: 'file', name: 'Filedata', multiple: true, hidden: true,
            });
            const attach = Object.assign(document.createElement('button'), {textContent: 'Attach files'});
            attach.onclick = () => picker.click();
            draft.append(attach, picker);
            picker.onchange = () => {
                const card = document.createElement('div');
                card.className = 'dL';
                const panel = document.createElement('div');
                panel.dataset.testid = 'attachment-item';
                const token = Object.assign(document.createElement('input'), {type: 'hidden', name: 'attach'});
                const link = document.createElement('a');
                link.href = '#attachment';
                link.title = 'Outreach brief.pdf (1.7 MB)';
                link.append(Object.assign(document.createElement('span'), {textContent: 'Outreach brief'}),
                            Object.assign(document.createElement('span'), {textContent: '.pdf (1.7 MB)'}));
                panel.append(token, link);
                card.append(panel);
                draft.append(card);
                setTimeout(() => {
                    token.value = 'completed-upload-id';
                    link.dataset.uploadComplete = 'true';
                }, 400);
            };
        }""")
        message = replace(MESSAGES[0], attachments=(Attachment("Outreach brief.pdf", b"test PDF"),))
        compose = prepare_message(self.page, PROFILE, message, self.stop)
        self.assertEqual(compose.locator("a[data-upload-complete]").count(), 1)
        compose.locator(".dL").evaluate("card => card.replaceWith(card.cloneNode(true))")
        verify_message(compose, PROFILE, message)
        self.assertEqual(self.page.evaluate("window.sent"), [])

    def test_gmail_paperclip_with_nested_tooltip_opens_one_picker(self):
        self.add_attachment_controls()
        self.page.get_by_role("button", name="Attach files", include_hidden=True).evaluate("""button => {
            button.setAttribute('aria-label', 'Attach files \u202a(⌘ShiftA)\u202c');
            const icon = document.createElement('span');
            icon.title = 'Attach files';
            icon.textContent = 'Paperclip';
            button.replaceChildren(icon);
        }""")
        message = replace(MESSAGES[0], attachments=(Attachment("brief.pdf", b"test PDF"),))
        compose = prepare_message(self.page, PROFILE, message, self.stop)
        self.assertEqual(compose.locator("#attachments [data-contents]").count(), 1)

    def test_batch_delay_starts_after_next_attachment_finishes_uploading(self):
        self.add_attachment_controls()
        messages = tuple(replace(message, attachments=(Attachment("brief.pdf", b"complete"),))
                         for message in MESSAGES)
        waits = []
        page = self.page

        class RecordingStop(threading.Event):
            def wait(self, seconds):
                state = page.evaluate("""() => ({
                    submitted: window.sent.length,
                    uploaded: [...get('attachments').children].map(card => card.dataset.contents),
                    progress: [...get('attachments').querySelectorAll('progress')].filter(bar => bar.position !== 1).length,
                })""")
                waits.append((seconds, state))
                return self.is_set()

        run_batch(page, PROFILE, messages, "timed", self.ledger, RecordingStop(),
                  lambda *_: True, lambda _: None, delay=5)
        self.assertEqual(waits, [(5, {"submitted": 1, "uploaded": ["complete"], "progress": 0})])
        self.assertEqual(page.evaluate("window.sent.length"), 2)

    def test_provider_error_is_reported_before_attachment_timeout(self):
        self.add_attachment_controls()
        self.page.locator("input[type=file]").evaluate("""picker => {
            picker.onchange = () => {
                const banner = document.createElement('div');
                banner.setAttribute('role', 'alert');
                banner.textContent = 'Upload failed. Try attaching again.';
                document.body.append(banner);
            };
        }""")
        message = replace(MESSAGES[0], attachments=(Attachment("brief.pdf", b"test PDF"),))
        with patch("draft_attachments.UPLOAD_TIMEOUT", 0.5), self.assertRaisesRegex(MergeError, "Upload failed"):
            prepare_message(self.page, PROFILE, message, self.stop)
        self.assertEqual(self.page.evaluate("window.sent"), [])

    def test_gmail_signature_layout_after_attachment_upload_is_available_for_review(self):
        self.add_attachment_controls()
        self.page.locator("input[type=file]").evaluate("""picker => {
            picker.addEventListener('change', () => {
                get('body').querySelector('table').removeAttribute('cellpadding');
            });
        }""")
        sheet = Sheet(("email", "name"), (
            (2, {"email": "alex@example.com", "name": "Alex"}),
            (3, {"email": "taylor@example.com", "name": "Taylor"}),
        ))
        messages = merge(sheet, "email", "", "", "Hi {{name}}", "Hello {{name}},",
                         signature_html='<table cellpadding="8"><tr><td><a href="https://example.org/">Sender</a></td></tr></table>',
                         attachments=(Attachment("brief.pdf", b"test PDF"),))
        reviews = []
        run_batch(self.page, PROFILE, messages, "formatted", self.ledger, self.stop,
                  lambda title, review, kind: reviews.append(review) or True, lambda _: None, delay=0)
        self.assertIn("Gmail web adjusted some formatting", reviews[0])
        sent = self.page.evaluate("window.sent")
        self.assertEqual(len(sent), 2)
        for draft in sent:
            self.assertIn('href="https://example.org/"', draft["html"])
            self.assertNotIn("cellpadding", draft["html"])
            self.assertEqual(draft["attachments"], [["brief.pdf", "test PDF"]])

    def test_replaced_attachment_blocks_send(self):
        self.add_attachment_controls()
        message = replace(MESSAGES[0], attachments=(Attachment("brief.pdf", b"original"),))
        compose = prepare_message(self.page, PROFILE, message, self.stop)
        self.page.locator(".dL").evaluate("card => card.replaceWith(card.cloneNode(true))")
        with self.assertRaisesRegex(MergeError, "attachments in the draft changed"):
            submit_message(compose, PROFILE, message, "attached", self.ledger, self.stop)
        self.assertEqual(self.page.evaluate("window.sent"), [])

    def test_outlook_uses_browse_this_computer_for_a_single_file_input(self):
        self.add_attachment_controls(outlook=True)
        # Keep the fixture's existing recipient widgets and exercise the
        # Outlook attachment menu on the composed page.
        compose = prepare_message(self.page, PROFILE, MESSAGES[0], self.stop)
        subject = compose.locator("[name=subjectbox]")
        attachments = (Attachment("file.txt", b"first"), Attachment("file.txt", b"second"))
        upload_attachments(subject, compose.locator("#send"), attachments, "outlook", lambda: None)
        verify_attachments(subject, attachments)
        self.assertEqual(compose.locator("#attachments > div").evaluate_all(
            "cards => cards.map(card => card.dataset.contents)"), ["first", "second"])

    def test_rejected_upload_stops_preparation(self):
        self.add_attachment_controls()
        self.page.locator("input[type=file]").evaluate("picker => { picker.onchange = null; }")
        message = replace(MESSAGES[0], body="See brief.pdf", attachments=(Attachment("brief.pdf", b"data"),))
        with patch("draft_attachments.UPLOAD_TIMEOUT", 0.3), self.assertRaisesRegex(MergeError, "completed attachments"):
            prepare_message(self.page, PROFILE, message, self.stop)
        self.assertEqual(self.page.evaluate("window.sent"), [])

    def test_attachment_content_changes_campaign_and_missing_file_is_rejected(self):
        path = Path(self.temporary.name) / "brief.pdf"
        path.write_bytes(b"version 1")
        original = read_attachments([str(path)])
        path.write_bytes(b"version 2")
        revised = read_attachments([str(path)])
        self.assertEqual(original[0].data, b"version 1")
        first = (replace(MESSAGES[0], attachments=original),)
        second = (replace(MESSAGES[0], attachments=revised),)
        self.assertNotEqual(campaign_key(GMAIL_URL, "me@example.com", first),
                            campaign_key(GMAIL_URL, "me@example.com", second))
        path.unlink()
        with self.assertRaisesRegex(MergeError, "Cannot read attachment 'brief.pdf'"):
            read_attachments([str(path)])

    def test_rich_template_personalizes_formatting_and_replaces_the_provider_signature(self):
        self.page.evaluate('''() => document.querySelector('#compose-new').addEventListener('click', () => {
          document.querySelector('#body').innerHTML = '<div>Provider signature</div>';
        })''')
        sheet = Sheet(('email', 'name'), ((2, {'email': 'alex@example.com', 'name': 'Alex & team'}),))
        [message] = merge(sheet, 'email', '', '', 'Hello {{name}}', '', body_html='''
          <h2 style="font-family: Georgia; color: #295c70">Hi {{name}}</h2>
          <table width="100%"><tr><td bgcolor="#d6ecda" style="padding: 12px"><b>Thanks!</b></td></tr></table>
          <a href="https://example.org/">Details</a><br><img src="https://example.org/photo.png" width="64" alt="Team photo">''',
            signature_html='<p><i>Jordan</i></p>')
        prepare_message(self.page, PROFILE, message, self.stop)
        draft = self.page.locator('#body')
        self.assertNotIn('Provider signature', draft.inner_text())
        self.assertIn('Hi Alex & team', draft.inner_text())
        self.assertIn('Jordan', draft.inner_text())
        self.assertEqual(draft.locator('img').get_attribute('width'), '64')
        draft.locator('h2').evaluate("heading => heading.style.color = 'red'")
        with self.assertRaisesRegex(MergeError, 'formatted draft changed'):
            submit_message(self.page, PROFILE, message, 'campaign', self.ledger, self.stop)
        self.assertEqual(self.page.evaluate('window.sent'), [])

    def test_inline_image_uses_the_mailbox_paste_handler(self):
        self.page.evaluate('''() => document.querySelector('#body').addEventListener('paste', event => {
          const file = event.clipboardData.files[0];
          if (!file) return;
          event.preventDefault();
          window.inlineFile = file.type;
          document.execCommand('insertHTML', false, '<img src="https://example.org/provider-upload.png">');
        })''')
        sheet = Sheet(('email',), ((2, {'email': 'alex@example.com'}),))
        html = f'<p>Before</p><img alt="Logo" width="42" src="data:image/png;base64,{PHOTO_DATA}"><p>After</p>'
        [message] = merge(sheet, 'email', '', '', 'Photo', '', body_html=html)
        prepare_message(self.page, PROFILE, message, self.stop)
        self.assertEqual(self.page.evaluate('window.inlineFile'), 'image/png')
        image = self.page.locator('#body img')
        self.assertEqual(image.get_attribute('src'), 'https://example.org/provider-upload.png')
        self.assertEqual(image.get_attribute('alt'), 'Logo')
        submit_message(self.page, PROFILE, message, 'campaign', self.ledger, self.stop)
        [sent] = self.page.evaluate('window.sent')
        self.assertIn('src="https://example.org/provider-upload.png"', sent['html'])
        self.assertEqual(self.ledger.status('campaign', message.to), 'submitted')

    def test_outlook_embeds_an_image_through_its_native_pictures_button(self):
        self.page.evaluate('''() => {
          const body = document.querySelector('#body');
          body.onfocus = document.querySelector('[name=subjectbox]').onfocus = null;
          body.addEventListener('paste', event => {
            if (event.clipboardData.files.length) window.filePasteRequested = true;
            event.preventDefault();
            body.innerHTML = event.clipboardData.getData('text/html');
          });
          const html = Object.getOwnPropertyDescriptor(Element.prototype, 'innerHTML');
          Object.defineProperty(HTMLTemplateElement.prototype, 'innerHTML', {
            get: html.get,
            set(markup) { html.set.call(this, markup.replace(/<img[^>]+mailmerge-inline:[^>]+>/g, '')); }
          });
          const button = document.createElement('button');
          button.textContent = 'Pictures';
          const input = document.createElement('input');
          input.type = 'file'; input.hidden = true;
          document.querySelector('#compose').prepend(button, input);
          let range;
          button.onmousedown = () => { range = window.getSelection().getRangeAt(0).cloneRange(); };
          button.onclick = () => input.click();
          input.onchange = () => {
            window.inlineFile = input.files[0].type;
            body.focus();
            window.getSelection().removeAllRanges();
            window.getSelection().addRange(range);
            const url = URL.createObjectURL(input.files[0]);
            const host = document.createElement('span');
            host.dataset.picture = '';
            const stored = new Image();
            stored.src = url;
            stored.id = 'native-outlook-image';
            stored.style.cssText = 'width: 0; height: 0';
            host.append(stored);
            const visible = new Image();
            visible.src = url;
            visible.style.width = '120px';
            host.attachShadow({mode: 'open'}).append(visible);
            range.deleteContents();
            range.insertNode(host);
          };
        }''')
        profile = {**PROFILE, 'provider': 'outlook'}
        sheet = Sheet(('email',), ((2, {'email': 'alex@example.com'}),))
        html = (f'<table><tr><td><img src="data:image/png;base64,{PHOTO_DATA}" alt="Logo" width="42"></td>'
                '<td>Picture caption</td></tr></table>')
        [message] = merge(sheet, 'email', '', '', 'Photo', '', body_html=html)
        prepare_message(self.page, profile, message, self.stop)
        self.assertIsNone(self.page.evaluate('window.filePasteRequested'))
        self.assertEqual(self.page.evaluate('window.inlineFile'), 'image/png')
        self.assertEqual(self.page.locator('[data-picture]').evaluate(
            'host => host.shadowRoot.querySelector("img").getBoundingClientRect().width'), 42)
        submit_message(self.page, profile, message, 'campaign', self.ledger, self.stop)
        self.assertEqual(self.ledger.status('campaign', message.to), 'submitted')

    def test_image_with_a_valid_url_but_broken_pixels_blocks_the_draft(self):
        self.context.route('https://example.org/broken.png', lambda route: route.abort())
        sheet = Sheet(('email',), ((2, {'email': 'alex@example.com'}),))
        [message] = merge(sheet, 'email', '', '', 'Photo', '',
                          body_html='<p>Photo</p><img src="https://example.org/broken.png" alt="Logo">')
        with patch('rich_draft.IMAGE_LOAD_WAIT', 0), self.assertRaisesRegex(MergeError, 'did not display'):
            prepare_message(self.page, PROFILE, message, self.stop)
        self.assertEqual(self.page.evaluate('window.sent'), [])

    def test_no_signature_removes_the_automatic_outlook_signature(self):
        self.page.evaluate('''() => {
          const body = document.querySelector('#body');
          body.onfocus = document.querySelector('[name=subjectbox]').onfocus = null;
          document.querySelector('#compose-new').addEventListener('click', () => {
            body.innerHTML = '<div><b>Mailbox signature</b></div>';
          });
        }''')
        profile = {**PROFILE, 'provider': 'outlook'}
        message = Message(2, 'alex@example.com', (), 'Hello', 'Hi Alex\n\nThanks!')
        prepare_message(self.page, profile, message, self.stop)
        self.assertEqual(self.page.locator('#body').inner_text().rstrip(), message.body)
        self.assertEqual(self.page.evaluate('window.sent'), [])

    def test_modern_outlook_confirms_the_exact_address_when_enter_is_too_early(self):
        self.page.evaluate('''() => {
          document.querySelector('#body').onfocus = document.querySelector('[name=subjectbox]').onfocus = null;
          const editor = document.createElement('div');
          editor.contentEditable = 'true';
          editor.setAttribute('aria-label', 'To');
          editor.style.minHeight = '24px';
          document.querySelector('[name=to]').replaceWith(editor);
          editor.addEventListener('keydown', event => {
            window.outlookToKey = event.key;
            if (event.key !== 'Enter') return;
            event.preventDefault();
            setTimeout(() => {
              const address = editor.textContent.trim();
              const picker = document.createElement('div');
              picker.setAttribute('role', 'listbox');
              picker.setAttribute('aria-label', 'Recipient Picker');
              for (const optionAddress of [address + '.other', address]) {
                const button = document.createElement('button');
                button.textContent = 'Use this address: ' + optionAddress;
                button.onclick = () => {
                  window.outlookSelectedAddress = optionAddress;
                  const chip = document.createElement('span');
                  chip.contentEditable = 'false';
                  chip.title = optionAddress;
                  chip.textContent = 'Committed recipient';
                  editor.replaceChildren(chip);
                  picker.remove();
                };
                picker.append(button);
              }
              document.body.append(picker);
            }, 200);
          });
        }''')
        profile = {**PROFILE, 'provider': 'outlook', 'to': spec('div[aria-label="To"]')}
        message = Message(2, 'alex@example.com', (), 'Hello', 'Hi Alex')
        prepare_message(self.page, profile, message, self.stop)
        self.assertEqual(self.page.evaluate('window.outlookToKey'), 'Enter')
        self.assertEqual(self.page.evaluate('window.outlookSelectedAddress'), message.to)
        self.assertEqual(self.page.locator('#to-row [contenteditable=false]').get_attribute('title'), message.to)
        self.page.locator('div[aria-label="To"]').evaluate("editor => editor.append('unresolved')")
        with self.assertRaisesRegex(MergeError, 'unresolved address in the To field'):
            verify_message(self.page, profile, message)
        self.assertEqual(self.page.evaluate('window.sent'), [])

    def test_modern_outlook_waits_for_a_directory_match_before_enter(self):
        self.page.evaluate('''() => {
          document.querySelector('#body').onfocus = document.querySelector('[name=subjectbox]').onfocus = null;
          const editor = document.createElement('div');
          editor.contentEditable = 'true';
          editor.setAttribute('aria-label', 'To');
          editor.style.minHeight = '24px';
          document.querySelector('[name=to]').replaceWith(editor);

          const picker = document.createElement('div');
          picker.setAttribute('role', 'listbox');
          picker.setAttribute('aria-label', 'Recipient Picker');
          document.body.append(picker);
          editor.oninput = () => setTimeout(() => {
            const option = document.createElement('div');
            option.setAttribute('role', 'option');
            option.textContent = 'Alexander Example - ' + editor.textContent.trim();
            picker.append(option);
          }, 250);
          editor.onkeydown = event => {
            if (event.key !== 'Enter') return;
            event.preventDefault();
            window.enterUsedReadyPicker = Boolean(picker.firstChild);
            if (!window.enterUsedReadyPicker) return;
            const chip = document.createElement('span');
            chip.contentEditable = 'false';
            chip.textContent = picker.firstChild.textContent;
            editor.replaceChildren(chip);
            picker.remove();
          };
        }''')
        profile = {**PROFILE, 'provider': 'outlook', 'to': spec('div[aria-label="To"]')}
        message = Message(2, 'alex@example.com', (), 'Hello', 'Hi Alex')
        prepare_message(self.page, profile, message, self.stop)
        self.assertTrue(self.page.evaluate('window.enterUsedReadyPicker'))
        self.assertEqual(self.page.evaluate('window.sent'), [])

    def test_setup_reopens_collapsed_rows_before_validating_mappings(self):
        selections = iter(('new', 'show_cc', 'to', 'cc', 'to_area', 'cc_area',
                           'subject', 'body', 'send', 'expand_recipients'))
        def select_control(page, title, kind, stop, **kwargs):
            key = next(selections)
            if key == 'body':
                page.locator('#body').click()
            return PROFILE[key]
        def answer(title, *_):
            return title != 'Is CC visible?'
        with patch('owa_browser.pick', side_effect=select_control):
            profile = calibrate(self.page, self.stop, answer, lambda _: None, 'gmail')
        self.assertEqual(profile['expand_recipients'], PROFILE['expand_recipients'])
        self.assertTrue(self.page.locator('#addresses').is_visible())
        self.assertEqual(self.page.evaluate('window.sent'), [])

    def test_visible_summary_reopens_rows_even_if_to_input_is_still_measurable(self):
        self.page.locator('#compose-new').click()
        self.page.evaluate('''() => {
          document.getElementById('expand-recipients').hidden = false;
        }''')
        self.assertTrue(self.page.locator('[name=to]').is_visible())
        ensure_recipient_fields(self.page, PROFILE)
        self.assertFalse(self.page.locator('#expand-recipients').is_visible())
        self.assertTrue(self.page.locator('[name=cc]').is_visible())

    def test_entire_batch_sends_exact_content_and_rerun_skips_all(self):
        logs = []
        run_batch(self.page, PROFILE, MESSAGES, "campaign", self.ledger, self.stop, lambda *_: True, logs.append, delay=0)
        sent = self.page.evaluate('window.sent')
        self.assertEqual(len(sent), 2)
        for actual, expected in zip(sent, MESSAGES):
            self.assertEqual(actual['to'], [expected.to])
            self.assertEqual(actual['cc'], list(expected.cc))
            self.assertEqual(actual['subject'], expected.subject)
            self.assertEqual(actual['body'].rstrip(), expected.body)
            self.assertEqual(self.ledger.status('campaign', expected.to), 'submitted')
        run_batch(self.page, PROFILE, MESSAGES, "campaign", self.ledger, self.stop, lambda *_: self.fail('No second approval'), logs.append, delay=0)
        self.assertEqual(len(self.page.evaluate('window.sent')), 2)

    def test_edited_body_is_rejected_before_any_send_attempt(self):
        prepare_message(self.page, PROFILE, MESSAGES[0], self.stop)
        self.page.locator('#body').fill('Changed after review')
        with self.assertRaisesRegex(MergeError, 'body'):
            submit_message(self.page, PROFILE, MESSAGES[0], 'campaign', self.ledger, self.stop)
        self.assertEqual(self.ledger.status('campaign', MESSAGES[0].to), 'pending')
        self.assertEqual(self.page.evaluate('window.sent'), [])

    def test_unresolved_typed_text_cannot_pass_recipient_verification(self):
        prepare_message(self.page, PROFILE, MESSAGES[0], self.stop)
        self.page.locator('[name=to]').fill(MESSAGES[0].to)
        with self.assertRaisesRegex(MergeError, 'unresolved'):
            verify_message(self.page, PROFILE, MESSAGES[0])

    def test_gmail_recipient_entry_activates_the_widget_and_generates_keyboard_events(self):
        self.page.evaluate('''() => {
          for (const input of document.querySelectorAll('#addresses input')) {
            const commit = input.onkeydown;
            const blur = input.onblur;
            input.onmousedown = () => input.dataset.active = 'true';
            input.onkeydown = event => {
              if (event.key.length === 1) input.dataset.typed = 'true';
              if (event.key === 'Tab' && input.value && (!input.dataset.typed || !input.dataset.active)) return;
              commit(event);
            };
            input.onblur = () => {
              if (input.value && (!input.dataset.typed || !input.dataset.active)) return;
              blur();
            };
          }
        }''')
        prepare_message(self.page, PROFILE, MESSAGES[0], self.stop)
        verify_message(self.page, PROFILE, MESSAGES[0])
        self.assertEqual(self.page.evaluate('window.sent'), [])

    def test_gmail_recipient_commits_even_when_tab_is_trapped_in_the_editor(self):
        self.page.evaluate('''() => {
          for (const input of document.querySelectorAll('#addresses input'))
            input.onkeydown = event => { if(event.key === 'Tab') event.preventDefault(); };
        }''')
        prepare_message(self.page, PROFILE, MESSAGES[0], self.stop)
        verify_message(self.page, PROFILE, MESSAGES[0])
        self.assertEqual(self.page.evaluate('window.sent'), [])

    def test_gmail_autocomplete_is_dismissed_before_subject_focus(self):
        self.page.evaluate('''() => {
          const overlay = document.createElement('div');
          overlay.id = 'autocomplete'; overlay.hidden = true;
          overlay.setAttribute('role', 'option');
          overlay.setAttribute('data-email', 'different@example.org');
          overlay.style.cssText = 'position:fixed;inset:0;background:white;z-index:10';
          document.body.append(overlay);
          for (const input of document.querySelectorAll('#addresses input')) {
            input.oninput = () => overlay.hidden = false;
            const keydown = input.onkeydown;
            input.onkeydown = event => {
              if(event.key === 'Escape') overlay.hidden = true;
              keydown(event);
            };
          }
        }''')
        prepare_message(self.page, PROFILE, MESSAGES[0], self.stop)
        verify_message(self.page, PROFILE, MESSAGES[0])
        self.assertFalse(self.page.locator('#autocomplete').is_visible())
        self.assertEqual(self.page.evaluate('window.sent'), [])

    def test_peoplekit_literal_option_commits_address_when_blur_does_not(self):
        self.page.evaluate('''() => {
          for (const input of document.querySelectorAll('#addresses input')) {
            input.setAttribute('role', 'combobox');
            const blurCommit = input.onblur;
            input.onblur = () => {};
            input.oninput = () => {
              document.querySelectorAll('[role=option]').forEach(e => e.remove());
              if(!input.value) return;
              const option = document.createElement('div');
              option.setAttribute('role', 'option');
              option.setAttribute('pkd-target', '1:'+input.value+';'+input.value);
              option.textContent = 'Literal address';
              option.onclick = () => { blurCommit(); option.remove(); };
              document.body.append(option);
            };
          }
          document.addEventListener('keydown', event => {
            if(event.key === 'Escape' && !document.querySelector('[role=option]'))
              document.getElementById('compose').hidden = true;
          });
        }''')
        prepare_message(self.page, PROFILE, MESSAGES[0], self.stop)
        verify_message(self.page, PROFILE, MESSAGES[0])
        self.assertEqual(self.page.evaluate('window.sent'), [])

    def test_scheduled_batch_waits_before_send_and_records_completion(self):
        path = Path(self.temporary.name) / 'schedule.json'
        when = datetime.now(timezone.utc) + timedelta(minutes=5)
        def wait_before_send(*_):
            self.assertEqual(self.page.evaluate('window.sent'), [])
            self.assertEqual(json.loads(path.read_text())['status'], 'waiting')
            return True
        with patch('owa_browser.wait_for_schedule', side_effect=wait_before_send) as wait:
            run_batch(self.page, PROFILE, MESSAGES[:1], 'campaign', self.ledger, self.stop,
                      lambda *_: True, lambda _: None, delay=0, scheduled_at=when, schedule_file=path)
        wait.assert_called_once()
        self.assertEqual(len(self.page.evaluate('window.sent')), 1)
        self.assertEqual(json.loads(path.read_text())['status'], 'complete')

    def test_cancelled_schedule_sends_nothing_and_records_cancellation(self):
        path = Path(self.temporary.name) / 'schedule.json'
        when = datetime.now(timezone.utc) + timedelta(minutes=5)
        with patch('owa_browser.wait_for_schedule', return_value=False), self.assertRaises(Cancelled):
            run_batch(self.page, PROFILE, MESSAGES[:1], 'campaign', self.ledger, self.stop,
                      lambda *_: True, lambda _: None, delay=0, scheduled_at=when, schedule_file=path)
        self.assertEqual(self.page.evaluate('window.sent'), [])
        self.assertEqual(self.ledger.status('campaign', MESSAGES[0].to), 'pending')
        self.assertEqual(json.loads(path.read_text())['status'], 'cancelled')

    def test_provider_mismatch_is_rejected(self):
        self.assertEqual(validate_provider_url('gmail', GMAIL_URL), GMAIL_URL)
        with self.assertRaises(MergeError):
            validate_provider_url('outlook', GMAIL_URL)


if __name__ == '__main__':
    unittest.main()
