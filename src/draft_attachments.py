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


GMAIL_ATTACH = re.compile(r"^Attach (?:a )?files?(?:\s*\([^)]*\))?$", re.I)
OUTLOOK_ATTACH = re.compile(r"^Attach(?: (?:a )?files?)?(?:\s*\([^)]*\))?$", re.I)
LOCAL_FILE = re.compile(r"^(?:Browse (?:this computer|this PC)|Computer|Choose files?)$", re.I)
CHOOSER_TIMEOUT = 5
UPLOAD_TIMEOUT = 90
PREPARED = WeakKeyDictionary()

READ_ATTACHMENTS = """(subject, names) => {
    const document = subject.ownerDocument;
    const scope = subject.closest('[role=dialog]') || document.body;
    const key = Symbol.for('web-mail-merge-attachment-nodes');
    const state = document[key] ??= {nodes: new WeakMap(), next: 0};
    const id = node => {
        if (!state.nodes.has(node)) state.nodes.set(node, ++state.next);
        return state.nodes.get(node);
    };
    const visible = node => {
        const box = node.getBoundingClientRect();
        return box.width > 0 && box.height > 0 && getComputedStyle(node).visibility === 'visible' &&
            !node.closest('[contenteditable], [role=alert], [role=menu], [role=tooltip], [role=alertdialog]');
    };
    // Gmail's attachment chips and Outlook builds that expose attachment cards
    // provide a second signal for files added or removed after review.
    const cardSelector = '.dL, [data-attachment-id], [data-testid*="attachment-item" i], ' +
        '[data-testid*="attachment-card" i], [aria-label^="Attachment:" i]';
    const cards = [...scope.querySelectorAll(cardSelector)].filter(visible);
    const candidates = [];
    const matches = new Set(names);
    const label = value => (value || '').trim().normalize('NFC');
    const fileLabel = value => label(value).replace(/^attachment:\\s*/i, '');
    for (const node of scope.querySelectorAll('span, div, a, button, [title], [aria-label], [data-filename]')) {
        const attrs = [
            node.getAttribute('title'), fileLabel(node.getAttribute('aria-label')),
            node.getAttribute('data-filename'), node.getAttribute('download')
        ];
        const named = attrs.map(label).find(value => matches.has(value));
        const text = node.childElementCount === 0 && label(node.textContent);
        const name = named || (matches.has(text) && text);
        if (!name || !visible(node)) continue;
        // Exact filename text in a card or control is useful when Outlook
        // truncates the displayed name but keeps the full name in a title.
        const card = node.closest(cardSelector);
        const control = node.closest('button, a, [role=button], [role=listitem]');
        if (named || card || control) candidates.push({node: card || node, name});
    }
    const files = candidates.filter(({node, name}, index) =>
        candidates.findIndex(other => other.node === node && other.name === name) === index &&
        !candidates.some(other => other.name === name && other.node !== node && node.contains(other.node))
    ).map(({node, name}) => [id(node), name]);
    const progress = [...scope.querySelectorAll('progress, [role=progressbar], [aria-busy=true]')];
    const statuses = cards.flatMap(card => [...card.querySelectorAll('[role=status], [aria-live]')]);
    const uploading = progress.some(node => node !== scope && visible(node)) ||
        statuses.some(node => visible(node) && /^(?:uploading|scanning)\\b/i.test(node.innerText.trim()));
    return {files, cards: cards.map(id), uploading};
}"""


def attachment_control(page, name):
    controls = page.get_by_role("button", name=name).or_(page.get_by_role("menuitem", name=name))
    return controls.or_(page.get_by_title(name)).and_(page.locator(":visible"))


def open_file_chooser(page, provider, check_stop):
    attach = attachment_control(page, GMAIL_ATTACH if provider == "gmail" else OUTLOOK_ATTACH)
    if provider == "gmail" and not attach.count():
        attach = page.locator('[command="Files"]:visible, [data-tooltip="Attach files" i]:visible')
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


def observed_attachments(subject, names, baseline):
    state = subject.evaluate(READ_ATTACHMENTS, list(names))
    files = {(node, name) for node, name in state["files"]} - baseline[0]
    cards = set(state["cards"]) - baseline[1]
    return files, cards, state["uploading"]


def upload_attachments(subject, send, attachments, provider, check_stop):
    page = subject.page
    names = Counter(normalize("NFC", file.name.strip()) for file in attachments)
    initial = subject.evaluate(READ_ATTACHMENTS, list(names))
    baseline = {(node, name) for node, name in initial["files"]}, set(initial["cards"])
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
            deadline = time.monotonic() + UPLOAD_TIMEOUT
            while time.monotonic() < deadline:
                check_stop()
                files, cards, uploading = observed_attachments(subject, names, baseline)
                if (not uploading and Counter(name for _, name in files) == names
                        and len(cards) <= len(attachments) and send.is_enabled()):
                    PREPARED[page] = names, baseline, files, cards
                    return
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
        _, baseline, expected_files, expected_cards = prepared
        files, cards, uploading = observed_attachments(subject, names, baseline)
        if not uploading and files == expected_files and cards == expected_cards:
            return
    raise MergeError("The attachments in the draft changed or could not be verified. Review the files and open a fresh draft.")
