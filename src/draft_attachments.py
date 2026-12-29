"""Upload local files through the mapped draft's webmail controls."""
from collections import Counter
from pathlib import Path
import re
import tempfile
import time
from unicodedata import normalize
from weakref import WeakKeyDictionary

from playwright.sync_api import TimeoutError as BrowserTimeout

from merge_core import MergeError


GMAIL_ATTACH = re.compile(r"^Attach(?: (?:a )?files?)?(?:[\s\u200e\u200f\u202a-\u202e]*\([^)]*\))?[\s\u200e\u200f\u202a-\u202e]*$", re.I)
OUTLOOK_ATTACH = re.compile(r"^Attach(?: (?:a )?files?)?(?:\s*\([^)]*\))?$", re.I)
LOCAL_FILE = re.compile(r"^(?:Browse (?:this computer|this PC)|Computer|Choose files?)$", re.I)
CHOOSER_TIMEOUT = 8
UPLOAD_TIMEOUT = 240
UPLOAD_START_TIMEOUT = 20
PREPARED = WeakKeyDictionary()

READ_ATTACHMENTS = r"""(subject, {names, gmail}) => {
    const document = subject.ownerDocument;
    const scope = (gmail && subject.closest('.M9')) || subject.closest('[role=dialog]') || document.body;
    const key = Symbol.for('web-mail-merge-attachment-nodes');
    const state = document[key] ??= {nodes: new WeakMap(), next: 0};
    const id = node => {
        if (!state.nodes.has(node)) state.nodes.set(node, ++state.next);
        return state.nodes.get(node);
    };
    const visible = node => {
        const box = node.getBoundingClientRect();
        return box.width > 0 && box.height > 0 && getComputedStyle(node).visibility === 'visible';
    };
    const inDraft = node => visible(node) && !node.closest(
        '[contenteditable]:not([contenteditable=false]), [role=alert], [role=menu], [role=tooltip], [role=alertdialog]');
    const cardSelector = '.dL, [data-attachment-id], [data-testid*="attachment-item" i], ' +
        '[data-testid*="attachment-card" i], [aria-label^="Attachment:" i]';
    const gmailLink = 'input[name=attach] + a, a[download], [download_url]';
    const cards = [...scope.querySelectorAll(cardSelector)].filter(inDraft);
    const candidates = [];
    const matches = new Set(names);
    const label = value => (value || '').trim().normalize('NFC');
    const fileLabel = value => label(value).replace(/^attachment:\s*/i, '')
        .replace(/\s+\(?\s*[\d.,]+\s*(?:[kmgt]i?b?|bytes?)\s*\)?$/i, '');
    const filenameFromDownload = value => (value || '').match(/^[^:]*:(.+?):https?:\/\//i)?.[1];
    const candidateSelector = 'span, div, a, button, [title], [aria-label], [data-filename], [data-attachment-name], [download_url]';
    for (const node of scope.querySelectorAll(candidateSelector)) {
        const card = node.closest(cardSelector);
        const link = gmail && node.closest(gmailLink);
        const control = node.closest('button, a, [role=button], [role=listitem]');
        const attrs = [
            node.getAttribute('title'), node.getAttribute('aria-label'), node.getAttribute('data-attachment-name'),
            node.getAttribute('data-filename'), node.getAttribute('download'),
            filenameFromDownload(node.getAttribute('download_url'))
        ];
        if (card || link || control) attrs.push(node.textContent);
        const name = attrs.flatMap(value => [label(value), fileLabel(value)]).find(value => matches.has(value));
        if (name && inDraft(node)) candidates.push({node: link || card || control || node, name});
    }
    const fileNodes = candidates.filter(({node, name}, index) =>
        candidates.findIndex(other => other.node === node && other.name === name) === index &&
        !candidates.some(other => other.name === name && other.node !== node && node.contains(other.node))
    );
    // Gmail's upload token survives a repaint of the filename or chip.
    const uploadToken = node => gmail && (node.matches('input[name=attach] + a')
        ? node.previousElementSibling : node.querySelector('input[name=attach]'));
    const attachmentId = node => {
        const token = uploadToken(node)?.value;
        const siteId = node.closest('[data-attachment-id]')?.getAttribute('data-attachment-id');
        return token ? 'gmail:' + token : siteId ? 'file:' + siteId : id(node);
    };
    const files = fileNodes.map(({node, name}) => [attachmentId(node), name]);
    const progress = [...scope.querySelectorAll('progress, [role=progressbar], [aria-busy=true]')];
    const statuses = [...scope.querySelectorAll('[role=status], [aria-live], [aria-label*="uploading" i]')];
    const busyText = /^(?:(?:still\s+)?uploading|scanning|attaching)(?:\s|…|\.{3}|$)/i;
    const inProgress = node => {
        if (node.getAttribute('aria-busy') === 'true') return true;
        if (node.tagName === 'PROGRESS') return node.position !== 1;
        const value = node.getAttribute('aria-valuenow');
        return value === null || Number(value) < Number(node.getAttribute('aria-valuemax') || 100);
    };
    const uploading = (scope !== document.body && scope.getAttribute('aria-busy') === 'true') ||
        progress.some(node => node !== scope && inDraft(node) && inProgress(node)) ||
        statuses.some(node => inDraft(node) && busyText.test(label(node.getAttribute('aria-label') || node.innerText))) ||
        fileNodes.some(({node}) => uploadToken(node)?.value === '' || node.getAttribute('aria-disabled') === 'true');
    const errors = [...document.querySelectorAll('[role=alert], [role=alertdialog], [role=dialog]')]
        .filter(node => node !== scope && !node.contains(subject) && visible(node))
        .map(node => label(node.innerText))
        .filter(text => text.length <= 360 && /(?:(?:upload|attachment) failed|failed to (?:attach|upload)|couldn.t (?:attach|upload)|blocked for security|attachment size limit|unable to (?:attach|upload)|try attaching again|sent as (?:a )?(?:Google Drive|OneDrive) link)/i.test(text));
    const trackedCards = cards.filter(card => !cards.some(nested => nested !== card && card.contains(nested)));
    const links = gmail ? [...scope.querySelectorAll(gmailLink)].filter(inDraft) : [];
    return {files, cards: [...trackedCards, ...links].map(attachmentId), uploading, errors};
}"""


def attachment_control(page, name):
    controls = page.get_by_role("button", name=name).or_(page.get_by_role("menuitem", name=name))
    controls = controls.and_(page.locator(":visible"))
    return controls if controls.count() else page.get_by_title(name).and_(page.locator(":visible"))


def open_file_chooser(page, provider, check_stop):
    name = GMAIL_ATTACH if provider == "gmail" else OUTLOOK_ATTACH
    attach = attachment_control(page, name)
    if provider == "gmail" and attach.count() != 1:
        attach = page.locator('[command="Files" i]:visible, [command="+Files" i]:visible, [data-tooltip^="Attach files" i]:visible')
    if provider == "outlook" and not attach.count():
        insert = page.get_by_role("tab", name="Insert", exact=True).and_(page.locator(":visible"))
        if insert.count() == 1:
            insert.click(timeout=CHOOSER_TIMEOUT * 1000)
            attach.first.wait_for(state="visible", timeout=CHOOSER_TIMEOUT * 1000)
    if attach.count() != 1:
        raise MergeError("Could not identify one Attach files control in the draft. Open the compose toolbar and try again with a fresh draft.")

    choosers = []

    def on_chooser(chooser):
        choosers.append(chooser)

    page.on("filechooser", on_chooser)
    try:
        attach.click(timeout=CHOOSER_TIMEOUT * 1000)
        deadline = time.monotonic() + CHOOSER_TIMEOUT
        local_file = attachment_control(page, LOCAL_FILE)
        selected_local = False
        while not choosers and time.monotonic() < deadline:
            check_stop()
            if provider == "outlook" and not selected_local and local_file.count() == 1:
                local_file.click(timeout=CHOOSER_TIMEOUT * 1000)
                selected_local = True
            else:
                page.wait_for_timeout(100)
        if len(choosers) != 1:
            raise MergeError("The mail website did not open one local attachment picker. Check its Attach menu and open a fresh draft.")
        return choosers[0]
    finally:
        page.remove_listener("filechooser", on_chooser)


def observed_attachments(subject, names, baseline, gmail):
    state = subject.evaluate(READ_ATTACHMENTS, {"names": list(names), "gmail": gmail})
    files = {(node, name) for node, name in state["files"]} - baseline[0]
    cards = set(state["cards"]) - baseline[1]
    errors = set(state["errors"]) - baseline[2]
    return files, cards, state["uploading"], errors


def upload_attachments(subject, send, attachments, provider, check_stop):
    page = subject.page
    gmail = provider == "gmail"
    names = Counter(normalize("NFC", file.name.strip()) for file in attachments)
    initial = subject.evaluate(READ_ATTACHMENTS, {"names": list(names), "gmail": gmail})
    baseline = {(node, name) for node, name in initial["files"]}, set(initial["cards"]), set(initial["errors"])
    PREPARED.pop(page, None)
    try:
        # Use local paths so the browser can read the exact previewed bytes
        # without sending large file buffers through the automation protocol.
        with tempfile.TemporaryDirectory(prefix="mail-merge-attachments-") as directory:
            paths = []
            for index, file in enumerate(attachments):
                check_stop()
                path = Path(directory) / str(index) / file.name
                path.parent.mkdir()
                path.write_bytes(file.data)
                paths.append(path)
            while paths:
                check_stop()
                chooser = open_file_chooser(page, provider, check_stop)
                check_stop()
                selected = paths if chooser.is_multiple() else paths[:1]
                chooser.set_files(selected, timeout=CHOOSER_TIMEOUT * 1000)
                paths = paths[len(selected):]
            started = False
            start = time.monotonic()
            deadline = start + UPLOAD_TIMEOUT
            while time.monotonic() < deadline:
                check_stop()
                files, cards, uploading, errors = observed_attachments(subject, names, baseline, gmail)
                if errors:
                    raise MergeError("The mail website reported an attachment error. " + sorted(errors)[0])
                if not uploading and Counter(name for _, name in files) == names and send.is_enabled():
                    PREPARED[page] = names, baseline, files, cards, gmail
                    return
                started = started or bool(files or cards or uploading)
                if not started and time.monotonic() - start >= UPLOAD_START_TIMEOUT:
                    break
                page.wait_for_timeout(200)
    except BrowserTimeout as exc:
        raise MergeError("The mail website timed out opening or filling its attachment picker. Check the draft before retrying.") from exc
    except OSError as exc:
        raise MergeError("The app could not prepare the local files for upload.") from exc
    raise MergeError(f"Could not verify the completed attachments: {', '.join(names)}. Check the draft for upload errors, file limits, or sharing prompts.")


def verify_attachments(subject, attachments):
    prepared = PREPARED.get(subject.page)
    names = Counter(normalize("NFC", file.name.strip()) for file in attachments)
    if prepared and prepared[0] == names:
        _, baseline, expected_files, expected_cards, gmail = prepared
        files, cards, uploading, errors = observed_attachments(subject, names, baseline, gmail)
        if not uploading and not errors and files == expected_files and cards == expected_cards:
            return
    raise MergeError("The attachments in the draft changed or could not be verified. Review the files and open a fresh draft.")
