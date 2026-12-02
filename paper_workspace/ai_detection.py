"""A Pangram AI-writing check of a draft's prose, and a capped rewrite loop for the passages it flags.

``pangram-check`` picks the prose of one document of a draft: its paragraphs,
abstract, list items and footnotes, and captions of 50 words or more.
Headings, the title, equations, tables, references, code, verbatim Typst
source and anything a model wrote while reading the PDF stay out. With no ``--confirm`` it prints the passages, words, billable
units and an estimated cost, says the text would leave the machine, and stops
with no network call. With ``--confirm`` it sends the passages to Pangram's
bulk API in as few items as fit, reads the results and records them in
``ai-detection.json`` beside the draft: per passage its line, label, score,
confidence, humanizer flag and word count, with the model version and the
date. A detector's reading is evidence about how a passage reads to that
detector, never a finding about who wrote it. A refused request, a failed job,
failed items and windows that could not be placed are recorded as what they
are, and none of them reads as a clean result.

``pangram-rewrite`` takes only the flagged passages, has claude-code rewrite
each one, holds any rewrite that changes a number, a citation marker, a
qualifier or a technical term, and saves the rest as copyedit proposals the
author accepts or rejects in the viewer. It then prints the re-check of only
the rewritten text, with its cost. Each passage gets at most ``--max-rounds``
rewrites, and a passage the detector still flags after them is reported, not
rewritten again.

The key comes from PANGRAM_API_KEY only. It goes in the request header and is
never written to the workspace, a log, the evidence or a child process.
"""
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from peerreviewagents import MAIN_DOCUMENT
from peerreviewagents.workspace import read_json, save_review, words, write_json

from .revisions import edit_safety_reasons, head, revision_lock, safety_reasons, snapshot, valid_id
from .run_view import source_sha256
from .scaffold_import import SPANS, scaffold_spans, span_at
from .source_edits import citation_markers

__all__ = ['EVIDENCE', 'Pangram', 'PangramError', 'add_subcommands', 'check_command', 'claude_rewriter',
           'detector_view', 'plan_check', 'rewrite', 'rewrite_command', 'run_check']

BASE_URL = 'https://text.external-api.pangram.com'
KEY_VARIABLE = 'PANGRAM_API_KEY'
MISSING_KEY = f'{KEY_VARIABLE} is not set. Set it with: export {KEY_VARIABLE}=<your Pangram API key>'
EVIDENCE = 'ai-detection.json'
DEFAULT_MODEL = 'pangram-4'
# Pangram bills one unit per started 100 words of an item, at least one unit an item, and takes at most
# 1,000 units in one request.
UNIT_WORDS, MAX_UNITS = 100, 1000
# Passages are packed into items of at most this many words, so few items pay the one-unit minimum.
ITEM_WORDS = 3000
# $0.05 a unit on the text model, less 20 percent on the bulk API. The docs do not print the price.
PRICE_PER_UNIT = 0.04
PRICE_NOTE = 'an estimate: check the price per unit at pangram.com/pricing'
LEAVES = "This sends the text to Pangram's servers: it leaves this machine."
READS_AS = 'A detector reads this as AI-written'
MIN_CAPTION_WORDS = 50
# Window labels, the most AI-written first. A label Pangram adds later ranks between these and Human Written,
# so an unknown label never reads as a clean result.
LABELS = ('AI-Generated', 'AI-Assisted')
HUMAN = 'Human Written'
FINAL = ('succeeded', 'failed', 'partial')
CAPTION = re.compile(r'(?:Figure|Caption): ')
REFERENCE_SECTION = re.compile(r'(?:\d+(?:\.\d+)*\.?\s+)?(?:references|bibliography|works cited|literature cited)',
                               re.I)
MODEL_WRITTEN = ('ai', 'ai-reconstructed')
# Every other kind of piece is prose: a paragraph, an abstract, a list item, a footnote or a supplement's
# paragraph, whatever name the converter gave it. A Paper Scaffold `source` piece is Typst kept verbatim.
NOT_PROSE = ('title', 'heading', 'equation', 'table', 'reference', 'figure-description', 'source', 'code')
# Passages in one item are joined by a blank line, so a window's offsets fall in one passage or across a joint.
JOINT = '\n\n'
# Quotes, dashes and spaces Pangram may normalise, each folded to one character so offsets stay put.
FOLD = str.maketrans({'‘': "'", '’': "'", '“': '"', '”': '"', '–': '-', '—': '-',
                      '−': '-', ' ': ' ', ' ': ' ', ' ': ' '})
REWRITE_PREFIX = 'ai-rewrite-'
DEFAULT_ROUNDS, MOST_ROUNDS = 3, 5
REWRITE_MODEL = 'claude-sonnet-5-5'
STATUS = {
    400: 'Pangram refused the request as malformed (400)',
    401: f'Pangram refused the key (401). Check {KEY_VARIABLE}',
    402: 'Pangram answered 402: the account is out of credit',
    403: 'Pangram answered 403: this key may not use that model, or the job belongs to another key',
    404: 'Pangram answered 404: it does not know that job. It keeps bulk results 48 hours',
    413: "Pangram answered 413: the request is over its 1,000 billable units",
    422: 'Pangram refused the request as invalid (422)',
    429: 'Pangram answered 429, too many requests, and kept answering it after the waits it asked for',
}


class PangramError(Exception):
    """A Pangram call that gave no result, in plain words, with the HTTP status when there was one."""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def api_key(environ=None):
    """The key from PANGRAM_API_KEY, or a PangramError whose message says how to set it."""
    key = (os.environ if environ is None else environ).get(KEY_VARIABLE, '').strip()
    if not key:
        raise PangramError(MISSING_KEY)
    return key


def retry_after(headers):
    """The wait a 429 asks for, in seconds, between 1 and 60, or 5 when it names none."""
    try:
        return min(60.0, max(1.0, float((headers or {}).get('Retry-After'))))
    except (TypeError, ValueError):
        return 5.0


def refusal(code, body, key):
    """One line for an HTTP error, with what Pangram said, and never the key."""
    said = ' '.join(str(body or '').split())[:300].rstrip('.')
    if key:
        said = said.replace(key, '[key]')
    lead = STATUS.get(code) or (f'Pangram had a server error ({code})' if code >= 500 else f'Pangram answered {code}')
    return lead + (f'. It said: {said}' if said else '') + '.'


class Pangram:
    """The few calls of Pangram's text API the check makes, over urllib.

    ``opener(request, timeout=...)`` sends one request and returns a response,
    as ``urllib.request.urlopen`` does. Tests pass one that answers from canned
    bodies, so no test reaches the network. ``sleep`` waits between polls and
    after a 429.
    """

    def __init__(self, key, *, base=BASE_URL, opener=None, sleep=time.sleep, timeout=60, retries=3):
        self._key = key
        self.base = base.rstrip('/')
        self.opener = opener or urllib.request.urlopen
        self.sleep = sleep
        self.timeout = timeout
        self.retries = retries

    def call(self, method, path, body=None):
        data = None if body is None else json.dumps(body).encode('utf-8')
        for attempt in range(self.retries + 1):
            request = urllib.request.Request(self.base + path, data=data, method=method, headers={
                'x-api-key': self._key, 'Content-Type': 'application/json', 'Accept': 'application/json',
                'User-Agent': 'paper-workbench'})
            try:
                with self.opener(request, timeout=self.timeout) as response:
                    return json.loads(response.read().decode('utf-8') or 'null')
            except urllib.error.HTTPError as error:
                # A 429 was not accepted, so asking again cannot send the text twice.
                if error.code == 429 and attempt < self.retries:
                    self.sleep(retry_after(error.headers))
                    continue
                try:
                    said = error.read().decode('utf-8', 'replace')
                except OSError:
                    said = ''
                raise PangramError(refusal(error.code, said, self._key), error.code) from None
            except OSError as error:
                reason = getattr(error, 'reason', error)
                raise PangramError(f'Pangram could not be reached: {reason}.') from None
            except (ValueError, UnicodeDecodeError):
                raise PangramError('Pangram answered with something that is not JSON.') from None

    def models(self):
        answer = self.call('GET', '/models')
        models = answer.get('models') if isinstance(answer, dict) else None
        if not isinstance(models, list):
            raise PangramError('Pangram did not list its models.')
        return [str(model) for model in models]

    def submit(self, items, model):
        answer = self.call('POST', '/bulk', {'items': items, 'model': model})
        if not isinstance(answer, dict) or not answer.get('bulk_id'):
            raise PangramError('Pangram took the request but named no job, so its results cannot be read.')
        return answer

    def status(self, bulk_id):
        answer = self.call('GET', '/bulk/' + urllib.parse.quote(str(bulk_id), safe=''))
        return answer if isinstance(answer, dict) else {}

    def wait(self, bulk_id, *, seconds=600, every=5):
        """The job's status once it is final, or its last status when ``seconds`` run out."""
        answer = {}
        for _ in range(max(1, math.ceil(seconds / every))):
            answer = self.status(bulk_id)
            if answer.get('status') in FINAL:
                break
            self.sleep(every)
        return answer

    def results(self, bulk_id):
        """Every item of a finished job, page by page, with the items Pangram failed."""
        items, failed, offset, limit = [], [], 0, 1000
        while True:
            answer = self.call('GET', f'/bulk/{urllib.parse.quote(str(bulk_id), safe="")}/results'
                                      f'?offset={offset}&limit={limit}')
            if not isinstance(answer, dict):
                raise PangramError('Pangram answered the results request with no results.')
            page = answer.get('items') or []
            items.extend(page)
            failed.extend(answer.get('failed_items') or [])
            offset += limit
            if not page or offset >= int(answer.get('total_items') or 0):
                return items, failed


def now():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def fingerprint(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def billable_words(text):
    """The larger of two word counts, so the estimate errs high. Pangram counts the words itself."""
    return max(len(words(text)), len(text.split()))


def units_of(word_count):
    return max(1, math.ceil(word_count / UNIT_WORDS))


def trimmed(line, start):
    """A line's text from ``start``, stripped, and where the stripped text starts in the line."""
    text = line[start:]
    start += len(text) - len(text.lstrip())
    return line[start:].rstrip(), start


def prose(paper, document=MAIN_DOCUMENT):
    """The passages of one document a detector should read, in order, one per piece of prose or long caption."""
    found = []
    for piece in paper.pieces(document):
        kind, section = piece.get('kind'), (piece.get('section') or '').strip()
        if piece.get('source') in MODEL_WRITTEN or REFERENCE_SECTION.fullmatch(section):
            continue
        first, last = piece['lines']
        for number in range(first, last + 1):
            line = paper.line_text(number, document)
            if kind in ('figure', 'caption'):
                if not CAPTION.match(line):
                    continue
                text, start = trimmed(line, CAPTION.match(line).end())
                if len(words(text)) < MIN_CAPTION_WORDS:
                    continue
            elif kind in NOT_PROSE or number != first:
                continue
            else:
                text, start = trimmed(line, 0)
            if text:
                found.append({'document': document, 'line': number, 'section': section, 'kind': kind,
                              'start': start, 'text': text, 'words': len(words(text)),
                              'fingerprint': fingerprint(text)})
    return found


def lineage(root, draft):
    """The draft and every draft before it, the latest first, as (id, folder) pairs."""
    root, chain, seen = Path(root).resolve(), [], set()
    while draft and draft not in seen:
        seen.add(draft)
        valid_id(draft)
        folder = root if draft == 'original' else root / 'revisions' / draft
        chain.append((draft, folder))
        record = folder / 'revision.json'
        draft = read_json(record).get('parent') if draft != 'original' and record.is_file() else None
    return chain


def evidence_of(folder, draft):
    path = Path(folder) / EVIDENCE
    return read_json(path) if path.is_file() else {'draft': draft, 'checks': [], 'rewrites': []}


def history(root, draft):
    """Every check and rewrite record of the draft and the drafts before it, the oldest first."""
    checks, rewrites = [], []
    for name, folder in reversed(lineage(root, draft)):
        record = evidence_of(folder, name)
        checks.extend({**check, 'draft': name} for check in record['checks'])
        rewrites.extend({**entry, 'draft': name} for entry in record['rewrites'])
    return checks, rewrites


def results(checks):
    """The latest checked result of each passage text, by its fingerprint."""
    found = {}
    for check in checks:
        for passage in check.get('passages', []):
            if passage.get('state') == 'checked':
                found[passage['fingerprint']] = {**passage, 'check': check['id'], 'draft': check['draft'],
                                                 'date': check['date'], 'model': check['model'],
                                                 'version': check.get('version')}
    return found


def save_record(root, folder, draft, kind, record):
    """Add a check or rewrite record to the draft's evidence, or replace the one with its id."""
    with revision_lock(root):
        evidence = evidence_of(folder, draft)
        rows = [row for row in evidence[kind] if row.get('id') != record.get('id')]
        position = next((index for index, row in enumerate(evidence[kind]) if row.get('id') == record.get('id')),
                        len(rows))
        rows.insert(position, record)
        evidence[kind] = rows
        write_json(Path(folder) / EVIDENCE, evidence)


def default_draft(root):
    return head(root)['revision_id']


def review_of(folder, review_id):
    path = Path(folder) / 'reviews' / f'{valid_id(review_id)}.json'
    if not path.is_file():
        raise ValueError(f'This draft has no review {review_id}.')
    decisions = Path(folder) / 'decisions' / f'{review_id}.json'
    return read_json(path), (read_json(decisions)['items'] if decisions.is_file() else {})


def proposed(folder, paper, rewrites, review_id):
    """The rewrites a review proposes that the author has not rejected, as passages to check."""
    review, items = review_of(folder, review_id)
    by_id = {finding['id']: finding for finding in review['findings']}
    found = []
    for entry in rewrites:
        finding = by_id.get(entry.get('finding'))
        if entry.get('review_id') != review_id or entry['status'] != 'proposed' or finding is None:
            continue
        if items.get(finding['id']) == 'rejected':
            continue
        text = finding['replacement']
        found.append({'document': entry['document'], 'line': entry['line'],
                      'section': paper.section_at(entry['line'], entry['document']) or '', 'kind': 'proposal',
                      'start': 0, 'text': text, 'words': len(words(text)), 'fingerprint': fingerprint(text),
                      'proposal': {'review_id': review_id, 'finding': finding['id']}})
    if not found:
        raise ValueError(f'Review {review_id} proposes no rewrite the author has not rejected.')
    return found


def scoped(passages, sections):
    if not sections:
        return passages
    names = {name.casefold() for name in sections}
    have = list(dict.fromkeys(passage['section'] for passage in passages))
    unknown = [name for name in sections if name.casefold() not in {section.casefold() for section in have}]
    if unknown:
        raise ValueError(f'No prose in section {", ".join(unknown)}. Sections with prose: '
                         + (', '.join(name or '(none)' for name in have) or 'none') + '.')
    return [passage for passage in passages if passage['section'].casefold() in names]


def packed(passages):
    """Consecutive passages in items of at most ITEM_WORDS words. A longer passage is an item of its own."""
    items, current, count = [], [], 0
    for passage in passages:
        size = billable_words(passage['text'])
        if current and count + size > ITEM_WORDS:
            items.append(current)
            current, count = [], 0
        current.append(passage)
        count += size
    return items + ([current] if current else [])


def item_text(passages):
    return JOINT.join(passage['text'] for passage in passages)


def plan_check(root, *, draft=None, document=None, sections=(), changed=False, proposals=None):
    """What a check would send, with no network call: the passages, the items and the units."""
    draft = draft or default_draft(root)
    folder, paper = snapshot(root, draft)
    document = document or MAIN_DOCUMENT
    if document not in paper.document_names():
        raise ValueError(f'Draft {draft} has no document {document}. It has: {", ".join(paper.document_names())}.')
    checks, rewrites = history(root, draft)
    if proposals:
        passages = proposed(folder, paper, [entry for entry in rewrites if entry['draft'] == draft], proposals)
    else:
        passages = prose(paper, document)
    passages = scoped(passages, sections)
    known = results(checks)
    already = [passage for passage in passages if passage['fingerprint'] in known] if changed else []
    passages = [passage for passage in passages if passage not in already]
    if not passages:
        raise ValueError('Nothing to check: every passage in scope already has a stored result.' if already
                         else 'Nothing to check: no prose in scope.')
    items = packed(passages)
    word_count = sum(billable_words(item_text(item)) for item in items)
    units = sum(units_of(billable_words(item_text(item))) for item in items)
    if units > MAX_UNITS:
        raise ValueError(f'This check is {units} billable units, over the {MAX_UNITS} Pangram takes in one request. '
                         'Check fewer sections at a time with --section.')
    return {'draft': draft, 'folder': folder, 'paper': paper, 'document': document, 'passages': passages,
            'items': items, 'units': units, 'words': word_count, 'already': len(already),
            'scope': {'document': document, 'sections': list(sections), 'changed': changed,
                      'proposals': proposals}}


def cost_lines(plan, price=PRICE_PER_UNIT):
    """The cost gate: what would be sent, what it may cost, and that the text leaves the machine."""
    scope = plan['scope']
    where = (f'the rewrites proposed in review {scope["proposals"]}' if scope['proposals']
             else f'{plan["document"]}, ' + (f'sections {", ".join(scope["sections"])}' if scope['sections']
                                              else 'every section'))
    lines = [f'Pangram check of draft {plan["draft"]}: {where}'
             + (', changed passages only' if scope['changed'] else '') + '.']
    if plan['already']:
        lines.append(f'{plan["already"]} passages already have a stored result and are left out.')
    sections = {}
    for passage in plan['passages']:
        count = sections.setdefault(passage['section'] or '(no section)', [0, 0])
        count[0] += 1
        count[1] += passage['words']
    lines.extend(f'  {name}: {passages} passages, {count} words' for name, (passages, count) in sections.items())
    lines.append(f'{len(plan["passages"])} passages, {plan["words"]} words, {plan["units"]} billable units in '
                 f'{len(plan["items"])} items.')
    lines.append(f'Estimated cost: ${plan["units"] * price:.2f} at ${price:.2f} a unit ({PRICE_NOTE}). '
                 'Pangram counts the words itself, so the bill can differ.')
    lines.append(LEAVES)
    return lines


def fold(text):
    """Text with whitespace runs as one space and quotes and dashes folded, and where each character came from."""
    chars, where = [], []
    for index, char in enumerate(text.translate(FOLD)):
        if char.isspace():
            if chars and chars[-1] != ' ':
                chars.append(' ')
                where.append(index)
            continue
        chars.append(char)
        where.append(index)
    return ''.join(chars), where


def located(sent, folded, window):
    """Where a window's text is in the sent text, word for word or once spaces and quotes are folded."""
    text = window.get('text')
    if not isinstance(text, str) or not text.strip():
        return None
    at = sent.find(text)
    if at >= 0:
        return at, at + len(text)
    needle, _ = fold(text.strip())
    hay, where = folded
    at = hay.find(needle)
    if at < 0 or not needle:
        return None
    return where[at], where[at + len(needle) - 1] + 1


def placed(sent, result):
    """Each window of a result with its span in the sent text, or ``None`` when it cannot be placed.

    Pangram's offsets count characters of the text it returns, which may be
    normalised. They are used as they are only when that text is the text sent.
    """
    folded = fold(sent)
    same = result.get('text') == sent
    for window in result.get('windows') or []:
        start, end = window.get('start_index'), window.get('end_index')
        if same and type(start) is int and type(end) is int and 0 <= start < end <= len(sent):
            yield window, (start, end)
        else:
            yield window, located(sent, folded, window)


def rank(label):
    return LABELS.index(label) if label in LABELS else len(LABELS) + (label == HUMAN)


def window_of(window, start, end):
    return {'label': window.get('label'), 'score': window.get('ai_assistance_score'),
            'confidence': window.get('confidence'), 'humanized': bool(window.get('is_humanized')),
            'humanizer_score': window.get('humanizer_score'), 'word_count': window.get('word_count'),
            'start': start, 'end': end}


def covered(spans, length):
    """The share of a passage's characters inside the spans."""
    total, reach = 0, 0
    for start, end in sorted(spans):
        start = max(start, reach)
        if end > start:
            total, reach = total + end - start, end
    return round(total / length, 3) if length else 0.0


def reading(passage):
    """A passage's reading from the windows on it: the most AI-written label, the top score, and the rest."""
    windows = passage['windows']
    if not windows:
        return {**passage, 'state': 'not_covered',
                'error': 'No window of the result fell on this passage, so the detector said nothing about it.'}
    top = min(windows, key=lambda window: (rank(window['label']), -(window['score'] or 0)))
    scores = [window['score'] for window in windows if isinstance(window['score'], (int, float))]
    humanizer = [window['humanizer_score'] for window in windows
                 if isinstance(window['humanizer_score'], (int, float))]
    flagged = [(window['start'] - passage['start'], window['end'] - passage['start'])
               for window in windows if window['label'] != HUMAN]
    return {**passage, 'state': 'checked', 'label': top['label'], 'flagged': top['label'] != HUMAN,
            'score': max(scores) if scores else None, 'confidence': top['confidence'],
            'humanized': any(window['humanized'] for window in windows),
            'humanizer_score': max(humanizer) if humanizer else None,
            'coverage': covered(flagged, len(passage['text']))}


def read_item(passages, result):
    """The passages of one item with the windows that fell on them, and the windows that fell on none."""
    sent = item_text(passages)
    spans, at = [], 0
    for passage in passages:
        spans.append((at, at + len(passage['text'])))
        at += len(passage['text']) + len(JOINT)
    found = [{**passage, 'windows': []} for passage in passages]
    unplaced = []
    for window, span in placed(sent, result):
        if span is None:
            unplaced.append({'label': window.get('label'), 'score': window.get('ai_assistance_score'),
                             'excerpt': ' '.join(str(window.get('text') or '').split())[:200]})
            continue
        for passage, (left, right) in zip(found, spans):
            start, end = max(span[0], left), min(span[1], right)
            if end > start and sent[start:end].strip():
                offset = passage['start'] - left
                passage['windows'].append(window_of(window, start + offset, end + offset))
    return [reading(passage) for passage in found], unplaced


def unchecked(passages, error):
    return [{**passage, 'windows': [], 'state': 'not_checked', 'error': error} for passage in passages]


def check_state(record):
    states = {passage['state'] for passage in record['passages']}
    if states == {'checked'} and not record['unplaced']:
        return 'complete'
    return 'partial' if 'checked' in states else 'failed'


def apply_results(record, items, answers, failed):
    """Fill a check record from a finished job's items and the items Pangram failed."""
    by_id = {str(answer.get('id')): answer for answer in answers if answer.get('id') is not None}
    by_index = {answer.get('index'): answer for answer in answers}
    failures = {str(item.get('id')): item for item in failed if item.get('id') is not None}
    passages, unplaced, versions = [], [], []
    for index, (entry, item) in enumerate(zip(record['items'], items)):
        answer = by_id.get(entry['id']) or by_index.get(index) or {}
        result = answer.get('result')
        if isinstance(result, dict):
            read, lost = read_item(item, result)
            entry.update(state='checked', stage=answer.get('stage'), version=result.get('version'),
                         prediction=result.get('prediction_short') or result.get('prediction'),
                         headline=result.get('headline'), fraction_ai=result.get('fraction_ai'),
                         fraction_ai_assisted=result.get('fraction_ai_assisted'),
                         fraction_human=result.get('fraction_human'), unplaced=len(lost))
            if result.get('version'):
                versions.append(str(result['version']))
            passages.extend(read)
            unplaced.extend({**window, 'item': entry['id']} for window in lost)
            continue
        failure = failures.get(entry['id']) or answer
        error = failure.get('error') or (f'No result: the item ended at stage {failure["stage"]}.'
                                         if failure.get('stage') else 'Pangram returned no result for this item.')
        entry.update(state='not_checked', stage=failure.get('stage'), error=str(error))
        passages.extend(unchecked(item, f'Not checked: {error}'))
    record.update(passages=passages, unplaced=unplaced, version=', '.join(dict.fromkeys(versions)) or None)
    record['state'] = check_state(record)
    return record


def stored(passage):
    """A passage as the evidence keeps it, with no key and nothing the check does not need."""
    return {key: value for key, value in passage.items() if key != 'item'}


def check_record(plan, check_id, model, price, date):
    items = [{'id': f'{plan["draft"]}-{check_id}-{index}', 'passages': len(item),
              'words': billable_words(item_text(item)), 'units': units_of(billable_words(item_text(item)))}
             for index, item in enumerate(plan['items'], 1)]
    return {'id': check_id, 'date': date, 'model': model, 'version': None, 'scope': plan['scope'],
            'bulk_id': None, 'state': 'not_sent', 'error': None, 'http_status': None, 'units': plan['units'],
            'words': plan['words'], 'price_per_unit': price, 'estimated_dollars': round(plan['units'] * price, 2),
            'items': items, 'unplaced': [],
            'passages': unchecked(plan['passages'], 'Not checked yet.')}


def next_id(evidence, prefix):
    taken = {row.get('id') for row in evidence}
    return next(f'{prefix}-{number}' for number in range(1, len(taken) + 2) if f'{prefix}-{number}' not in taken)


def run_check(root, plan, client, *, model=DEFAULT_MODEL, price=PRICE_PER_UNIT, seconds=600, every=5, date=None):
    """Send a planned check to Pangram, record what came back beside the draft, and return the record.

    The record is written before the job is polled, with its bulk id, so a
    check that is still running when ``seconds`` run out can be read later
    with ``fetch_check``. A request Pangram refuses is recorded with its
    status, and every passage of it as not checked.
    """
    folder, draft = plan['folder'], plan['draft']
    listed = client.models()
    if model not in listed:
        raise PangramError(f'Pangram does not list model {model} for this key. It lists: {", ".join(listed)}.')
    record = check_record(plan, next_id(evidence_of(folder, draft)['checks'], 'check'), model, price, date or now())
    payload = [{'id': entry['id'], 'text': item_text(item)} for entry, item in zip(record['items'], plan['items'])]
    try:
        answer = client.submit(payload, model)
    except PangramError as error:
        record.update(state='refused', error=str(error), http_status=error.status,
                      passages=unchecked(plan['passages'], f'Not checked: {error}'))
        save_record(root, folder, draft, 'checks', record)
        return record
    record.update(bulk_id=answer['bulk_id'], state='pending', submitted=len(answer.get('accepted_items') or []))
    save_record(root, folder, draft, 'checks', record)
    return finish(root, folder, draft, record, plan['items'], client, answer.get('failed_items') or [],
                  seconds=seconds, every=every)


def finish(root, folder, draft, record, items, client, refused=(), *, seconds=600, every=5):
    try:
        status = client.wait(record['bulk_id'], seconds=seconds, every=every)
        record['bulk_status'] = status.get('status')
        if status.get('status') not in FINAL:
            record.update(state='pending', error=f'The job was still {status.get("status") or "unknown"} when the '
                          f'wait ran out. Read it later with --fetch {record["id"]}, within 48 hours.')
        else:
            answers, failed = client.results(record['bulk_id'])
            apply_results(record, items, answers, [*refused, *failed])
            record['error'] = None
            if status.get('status') == 'failed' and record['state'] != 'failed':
                record['state'] = 'partial'
    except PangramError as error:
        if error.status == 404:
            # Pangram keeps bulk results 48 hours, so a job it no longer knows has no results to read.
            record.update(state='failed', error=str(error), http_status=404,
                          passages=[{**passage, 'state': 'not_checked', 'error': f'Not checked: {error}'}
                                    for passage in record['passages']])
        else:
            record.update(state='pending', error=f'{error} The job may still finish. Read it later with --fetch '
                          f'{record["id"]}, within 48 hours.', http_status=error.status)
    save_record(root, folder, draft, 'checks', record)
    return record


def fetch_check(root, check_id, client, *, draft=None, seconds=600, every=5):
    """Read the results of a recorded check that was still running, at no cost, and record them."""
    draft = draft or default_draft(root)
    folder, _ = snapshot(root, draft)
    record = next((row for row in evidence_of(folder, draft)['checks'] if row['id'] == check_id), None)
    if record is None:
        raise ValueError(f'Draft {draft} has no check {check_id}.')
    if not record.get('bulk_id'):
        raise ValueError(f'Check {check_id} never reached Pangram, so it has no results to read.')
    if record['state'] != 'pending':
        raise ValueError(f'Check {check_id} is {record["state"]}, not pending, so there is nothing more to read.')
    sizes = [entry['passages'] for entry in record['items']]
    passages = [stored(passage) for passage in record['passages']]
    if sum(sizes) != len(passages):
        raise ValueError(f'Check {check_id} does not hold the passages it sent.')
    items, at = [], 0
    for size in sizes:
        items.append([{key: value for key, value in passage.items()
                       if key not in ('windows', 'state', 'error')} for passage in passages[at:at + size]])
        at += size
    return finish(root, folder, draft, record, items, client, seconds=seconds, every=every)


def place(passage):
    where = f'{passage["document"]} line {passage["line"]}'
    return where + (f' ({passage["section"]})' if passage.get('section') else '')


def reading_line(passage):
    bits = [passage['label'], f'{passage["confidence"]} confidence' if passage.get('confidence') else None,
            f'score {passage["score"]:.2f}' if isinstance(passage.get('score'), (int, float)) else None,
            f'{round(100 * passage["coverage"])} percent of the passage' if passage.get('coverage') else None,
            'humanizer flag set' if passage.get('humanized') else None, f'{passage["words"]} words']
    return ', '.join(bit for bit in bits if bit)


def report_lines(record, draft):
    """What a check found, in plain lines. Anything short of a complete check says so first."""
    model = record['model'] + (f' version {record["version"]}' if record.get('version') else '')
    lines = [f'{record["id"]} of draft {draft}, Pangram model {model}: {record["state"].replace("_", " ")}.']
    if record.get('error'):
        lines.append(record['error'])
    passages = record['passages']
    flagged = [passage for passage in passages if passage.get('flagged')]
    missing = [passage for passage in passages if passage['state'] != 'checked']
    checked = len(passages) - len(missing)
    if record['state'] in ('refused', 'pending'):
        lines.append(f'No passage has a result. {len(passages)} passages are not checked.')
        return lines
    lines.append(f'{checked} of {len(passages)} passages checked. {len(flagged)} flagged.')
    if flagged:
        lines.append(f'{READS_AS}:')
        lines.extend(f'  {place(passage)}: {reading_line(passage)}' for passage in flagged)
    if missing:
        lines.append('Not checked, so this is not a clean result for them:')
        lines.extend(f'  {place(passage)}: {passage["error"]}' for passage in missing)
    if record['unplaced']:
        lines.append(f'{len(record["unplaced"])} windows of the result could not be placed in the text sent, so '
                     'they are recorded but not on any passage:')
        lines.extend(f'  {window["label"]}: "{window["excerpt"]}"' for window in record['unplaced'])
    return lines


# The rewrite loop.

SCHEMA = {'type': 'object', 'additionalProperties': False, 'required': ['rewrite'],
          'properties': {'rewrite': {'type': 'string', 'description': 'The rewritten passage, one paragraph'}}}
INHERITED = ('HOME', 'PATH', 'LANG', 'LC_ALL', 'LC_CTYPE', 'TZ', 'TMPDIR', 'SHELL', 'USER', 'LOGNAME',
             'XDG_RUNTIME_DIR', 'XDG_CACHE_HOME', 'SSL_CERT_FILE', 'SSL_CERT_DIR', 'REQUESTS_CA_BUNDLE',
             'NODE_EXTRA_CA_CERTS', 'HTTP_PROXY', 'HTTPS_PROXY', 'NO_PROXY', 'http_proxy', 'https_proxy', 'no_proxy')
IMPOSED = {'CLAUDE_CODE_DISABLE_AUTO_MEMORY': '1', 'TERM': 'dumb', 'CI': '1'}
SAMPLE_WORDS, SAMPLES = 150, 3
BRIEF = """You are editing one passage of a scientific manuscript for its author. Rewrite it as plain, specific \
writing in the author's own voice. The author's other passages below show that voice.

Keep exactly:
1. Every number, with its unit, in the same order.
2. Every citation marker, such as @key or [12], in the same order.
3. Every technical term, symbol, gene or protein name and abbreviation.
4. Every claim, with the strength the author gave it. Words such as not, no, may, might, could, can, must, \
should, significant, associated and causes stay as they are.

Do not add or drop a fact, a result, a hedge or a citation. Prefer concrete words to abstract ones. Cut filler, \
stock phrases and sentences that only announce what follows. Vary sentence length as the author does. Write one \
paragraph with no line breaks and no markup.

Answer with JSON: {"rewrite": "<the passage>"}."""


def child_environment():
    """The rewriter's environment, built rather than inherited: no API key and no Pangram key."""
    built = {key: os.environ[key] for key in INHERITED if os.environ.get(key)}
    built.update(IMPOSED)
    return built


def rewrite_prompt(request):
    samples = '\n\n'.join(f'Sample {index}:\n{text}' for index, text in enumerate(request['samples'], 1))
    parts = [BRIEF, "The author's voice, from other passages of the manuscript:\n\n" + (samples or '(none)'),
             f'The passage, from the section {request["section"] or "with no name"}:\n\n{request["text"]}']
    if request.get('refused'):
        parts.append('Your last rewrite was refused because: ' + '. '.join(request['refused'])
                     + '. Rewrite the passage again and keep what it changed.')
    return '\n\n'.join(parts)


def claude_rewriter(*, model=REWRITE_MODEL, binary='claude', timeout=300):
    """A rewriter that asks claude-code for one rewrite, with no tools, settings or session kept.

    It runs in an empty folder with a built environment, so no API key and no
    Pangram key reaches it, and answers through a JSON schema.
    """
    found = shutil.which(binary)
    if not found:
        raise ValueError('claude is not installed or not on this PATH, so no rewrite can be made: install '
                         'Claude Code and check that `claude --version` runs in this shell.')

    def rewrite(request):
        command = [found, '-p', rewrite_prompt(request), '--tools', '', '--setting-sources', '',
                   '--disable-slash-commands', '--model', model, '--permission-mode', 'dontAsk',
                   '--permission-prompts', 'none', '--no-session-persistence', '--json-schema', json.dumps(SCHEMA), '--output-format', 'json']
        with tempfile.TemporaryDirectory(prefix='paper-workbench-rewrite-') as directory:
            try:
                done = subprocess.run(command, cwd=directory, env=child_environment(), capture_output=True,
                                      text=True, timeout=timeout, encoding='utf-8', errors='replace')
            except subprocess.TimeoutExpired:
                raise ValueError(f'claude-code gave no answer in {timeout} seconds.') from None
        try:
            result = json.loads(done.stdout)
        except ValueError:
            raise ValueError('claude-code did not answer with JSON: '
                             + ' '.join((done.stderr or done.stdout).split())[:300]) from None
        if not isinstance(result, dict) or result.get('is_error'):
            said = result.get('result') if isinstance(result, dict) else result
            raise ValueError('claude-code ended with an error: ' + ' '.join(str(said).split())[:300])
        answer = next((result[key] for key in ('structured_output', 'structuredOutput')
                       if isinstance(result.get(key), dict)), None)
        if answer is None and isinstance(result.get('result'), str):
            try:
                answer = json.loads(result['result'])
            except ValueError:
                answer = None
        if not isinstance(answer, dict) or not isinstance(answer.get('rewrite'), str):
            raise ValueError('claude-code answered with no rewrite.')
        return answer['rewrite']

    rewrite.model = model
    return rewrite


TERM_EDGE = '.,;:!?()[]{}"\'‘’“”'
PLAIN_NUMBER = re.compile(r'[+-]?\d+(?:[.,:/-]\d+)*%?')
POSSESSIVE = re.compile("['’]s$")


def terms(text):
    """The technical tokens of a text: abbreviations, symbols, and words with digits or capitals inside."""
    found = set()
    for token in text.split():
        token = POSSESSIVE.sub('', token.strip(TERM_EDGE))
        if not token or token[0] in '@[' or PLAIN_NUMBER.fullmatch(token):
            continue
        if (any(char.isdigit() for char in token) or any(char.isupper() for char in token[1:])
                or any('Ͱ' <= char <= 'Ͽ' or char in 'µ±×°' for char in token)):
            found.add(token)
    return found


def rewrite_reasons(passage, entry, line, text):
    """Why a rewrite of a manuscript passage cannot be proposed, or an empty list.

    These are the copy-edit guards: numbers and their order, qualifiers and
    inference terms, markup and line breaks, and citation markers. To them are
    added technical terms, an unchanged passage and a big change in length.
    """
    if not text.strip():
        return ['The rewrite is empty']
    finding = {'anchor_text': passage['text'], 'replacement': text, 'start': passage['start'],
               'end': passage['start'] + len(passage['text'])}
    if entry is not None:
        reasons = edit_safety_reasons(entry, finding, line)
    else:
        reasons = safety_reasons(passage['text'], text, literal=True)
        revised = line[:finding['start']] + text + line[finding['end']:]
        if citation_markers(line) != citation_markers(revised):
            reasons.append('Citation markers or their order changed')
    before, after = terms(passage['text']), terms(text)
    if before - after:
        reasons.append('Technical terms dropped: ' + ', '.join(sorted(before - after)))
    if after - before:
        reasons.append('Technical terms added: ' + ', '.join(sorted(after - before)))
    if ' '.join(text.split()) == ' '.join(passage['text'].split()):
        reasons.append('The rewrite is the passage unchanged')
    ratio = len(words(text)) / max(1, len(words(passage['text'])))
    if not 0.5 <= ratio <= 1.5:
        reasons.append('The rewrite is much shorter or longer than the passage, so it may drop or add a claim')
    return reasons


def samples_for(passage, passages, known):
    """Up to three other passages in the author's voice: the ones the detector read as human-written first."""
    def order(other):
        result = known.get(other['fingerprint'])
        return (0 if result and not result.get('flagged') else 1, other['section'] != passage['section'])

    pool = [other for other in passages if other['fingerprint'] != passage['fingerprint']
            and other['kind'] == 'paragraph' and not (known.get(other['fingerprint']) or {}).get('flagged')]
    chosen = []
    for other in sorted(pool, key=order)[:SAMPLES]:
        tokens = other['text'].split()
        chosen.append(' '.join(tokens[:SAMPLE_WORDS]) + (' ...' if len(tokens) > SAMPLE_WORDS else ''))
    return chosen


def origin_of(fingerprint_, rewrites):
    """The manuscript text a chain of rewrites started from, by fingerprint."""
    for entry in reversed(rewrites):
        if entry.get('to') == fingerprint_:
            return entry['origin']
    return fingerprint_


def rounds_of(origin, rewrites):
    return max((entry['round'] for entry in rewrites if entry['origin'] == origin), default=0)


def frontier(passage, draft, rewrites, decided, known):
    """The text a further rewrite of a passage starts from, its fingerprint and the reading it has.

    That is the latest rewrite proposed for the passage on this draft that
    the author has not rejected, or the passage itself.
    """
    for entry in reversed(rewrites):
        if (entry['draft'] == draft and entry['status'] == 'proposed' and entry['from_passage'] == passage['fingerprint']
                and decided.get(entry['review_id'], {}).get(entry['finding']) != 'rejected'):
            return entry, known.get(entry['to'])
    return None, known.get(passage['fingerprint'])


def rewrite(root, rewriter, *, draft=None, document=None, sections=(), max_rounds=DEFAULT_ROUNDS,
            review_id=None, date=None):
    """Propose rewrites of the passages a detector flagged, as a copyedit review of the draft.

    Returns what happened to each flagged passage: proposed, held with the
    reasons, waiting for a re-check, no longer flagged, or still flagged
    after ``max_rounds`` rewrites. Nothing is sent to Pangram.
    """
    if type(max_rounds) is not int or not 1 <= max_rounds <= MOST_ROUNDS:
        raise ValueError(f'The round limit must be between 1 and {MOST_ROUNDS}.')
    draft = draft or default_draft(root)
    folder, paper = snapshot(root, draft)
    document = document or MAIN_DOCUMENT
    checks, rewrites = history(root, draft)
    if not checks:
        raise ValueError(f'Draft {draft} and the drafts before it have no Pangram check. Run pangram-check first.')
    known = results(checks)
    passages = prose(paper, document)
    reviews = {entry['review_id'] for entry in rewrites if entry['draft'] == draft}
    decided = {name: review_of(folder, name)[1] for name in reviews if (folder / 'reviews' / f'{name}.json').is_file()}
    taken = {path.stem for path in (folder / 'reviews').glob('*.json')} if (folder / 'reviews').is_dir() else set()
    review_id = valid_id(review_id or next(f'{REWRITE_PREFIX}{n}' for n in range(1, len(taken) + 2)
                                           if f'{REWRITE_PREFIX}{n}' not in taken))
    if review_id in taken:
        raise ValueError(f'Draft {draft} already has a review {review_id}.')
    spans = scaffold_spans(folder, paper) if (folder / SPANS).is_file() else {}
    outcome, findings, records = [], [], []
    date = date or now()
    for passage in scoped(passages, sections):
        latest, result = frontier(passage, draft, rewrites, decided, known)
        if result is None:
            if latest:
                outcome.append({**passage, 'status': 'not_rechecked', 'review_id': latest['review_id']})
            continue
        if not result.get('flagged'):
            if latest:
                outcome.append({**passage, 'status': 'cleared', 'review_id': latest['review_id']})
            continue
        start = latest['to'] if latest else passage['fingerprint']
        origin = latest['origin'] if latest else origin_of(passage['fingerprint'], rewrites)
        used = rounds_of(origin, rewrites)
        if used >= max_rounds:
            outcome.append({**passage, 'status': 'stays_flagged', 'rounds': used, 'reading': result})
            continue
        entry = span_at(spans, document, passage['line']) if spans else None
        if spans and not (entry and entry.get('editable')):
            outcome.append({**passage, 'status': 'held', 'reading': result,
                            'reasons': ['This passage has no editable native source span, so a rewrite of it '
                                        'could not be published as a draft']})
            continue
        source = passage['text']
        if latest:
            review, _ = review_of(folder, latest['review_id'])
            source = next(f['replacement'] for f in review['findings'] if f['id'] == latest['finding'])
        replaces = (f' It replaces the rewrite in review {latest["review_id"]}, which the detector still flags. '
                    'Reject that one.') if latest else ''
        line = paper.line_text(passage['line'], document)
        request = {'text': source, 'section': passage['section'], 'samples': samples_for(passage, passages, known)}
        reasons, text = [], None
        for _ in range(2):
            try:
                text = rewriter({**request, 'refused': reasons})
            except ValueError as error:
                reasons = [str(error)]
                break
            reasons = rewrite_reasons(passage, entry, line, text)
            if not reasons:
                break
        record = {'id': f'{review_id}:{passage["line"]}', 'review_id': review_id, 'date': date,
                  'model': getattr(rewriter, 'model', None), 'document': document, 'line': passage['line'],
                  'from_passage': passage['fingerprint'], 'from': start, 'origin': origin, 'round': used + 1,
                  'reading': {key: result.get(key) for key in ('check', 'draft', 'label', 'confidence', 'score')}}
        if reasons:
            records.append({**record, 'status': 'held', 'reasons': reasons, 'to': None, 'finding': None})
            outcome.append({**passage, 'status': 'held', 'reasons': reasons, 'round': used + 1, 'reading': result})
            continue
        findings.append({'category': 'copyedit', 'kind': 'edit', 'document': document, 'line': passage['line'],
                         'quote': passage['text'], 'replacement': text,
                         'title': 'Rewrite of a passage a detector reads as AI-written',
                         'comment': f'{READS_AS}: {reading_line({**result, "words": passage["words"]})}, in '
                                    f'{result["check"]} of draft {result["draft"]}. Rewrite {used + 1} of at most '
                                    f'{max_rounds}. Accept it only if it says what the passage says.' + replaces,
                         'evidence_lines': [passage['line']]})
        records.append({**record, 'status': 'proposed', 'reasons': [], 'to': fingerprint(text),
                        'finding': f'{review_id}-{len(findings)}'})
        outcome.append({**passage, 'status': 'proposed', 'round': used + 1, 'reading': result})
    saved = None
    if findings:
        response = {'paper_id': paper.paper_id, 'source_sha256': source_sha256(paper),
                    'summary': f'Rewrites of {len(findings)} passages a detector reads as AI-written',
                    'findings': findings, 'limitations': [
                        'A detector reading is evidence about how a passage reads to that detector, not a finding '
                        'about who wrote it.',
                        'The guards keep numbers, citation markers, qualifiers and technical terms. They cannot '
                        'prove a rewrite keeps every claim, so read each one before accepting it.']}
        saved = save_review(folder, response, review_id)
        placed_ids = {finding['id'] for finding in saved['findings'] if finding.get('placement') == 'anchored'}
        for record in records:
            if record['status'] == 'proposed' and record['finding'] not in placed_ids:
                record.update(status='held', reasons=['The passage could not be placed in the draft'])
    for record in records:
        save_record(root, folder, draft, 'rewrites', record)
    return {'draft': draft, 'review_id': review_id if saved else None, 'outcome': outcome,
            'records': records}


def rewrite_lines(result, max_rounds):
    lines = []
    by_status = {}
    for passage in result['outcome']:
        by_status.setdefault(passage['status'], []).append(passage)
    if result['review_id']:
        lines.append(f'Saved {len(by_status.get("proposed", []))} proposed rewrites as review {result["review_id"]} '
                     f'of draft {result["draft"]}. Accept or reject each one in the viewer.')
    for passage in by_status.get('held', []):
        lines.append(f'Held {place(passage)}: ' + '. '.join(passage['reasons']) + '.')
    for passage in by_status.get('stays_flagged', []):
        lines.append(f'{place(passage)} still reads as AI-written to the detector after {passage["rounds"]} '
                     f'rewrites, the limit of {max_rounds}. It is left for the author.')
    for passage in by_status.get('not_rechecked', []):
        lines.append(f'{place(passage)}: the rewrite in {passage["review_id"]} has not been re-checked yet, so '
                     'it is not rewritten again.')
    for passage in by_status.get('cleared', []):
        lines.append(f'{place(passage)}: the rewrite in {passage["review_id"]} no longer reads as AI-written to '
                     'the detector. Accept or reject it in the viewer.')
    if not result['outcome']:
        lines.append('No passage in scope is flagged, so nothing was rewritten.')
    return lines


# The viewer's panel.

def detector_view(root, draft):
    """What the viewer shows of the checks: the draft's flagged passages and every result that is not clean."""
    try:
        folder, paper = snapshot(root, draft)
        checks, rewrites = history(root, draft)
    except (OSError, ValueError):
        return {'draft': draft, 'checks': [], 'flagged': [], 'not_checked': [], 'proposals': [], 'human': 0,
                'wording': READS_AS}
    known = results(checks)
    flagged, human, not_checked = [], 0, []
    latest = {}
    for check in checks:
        for passage in check.get('passages', []):
            latest[passage['fingerprint']] = {**passage, 'check': check['id'], 'draft': check['draft']}
    passages = [passage for document in paper.document_names() for passage in prose(paper, document)]
    for passage in passages:
        result = known.get(passage['fingerprint'])
        rounds = rounds_of(origin_of(passage['fingerprint'], rewrites), rewrites)
        if result and result.get('flagged'):
            flagged.append({key: result.get(key) for key in (
                'label', 'score', 'confidence', 'humanized', 'humanizer_score', 'coverage', 'check', 'draft',
                'date', 'model', 'version')} | {'document': passage['document'], 'line': passage['line'],
                                                 'section': passage['section'], 'words': passage['words'],
                                                 'rounds': rounds})
        elif result:
            human += 1
        elif passage['fingerprint'] in latest:
            last = latest[passage['fingerprint']]
            not_checked.append({'document': passage['document'], 'line': passage['line'],
                                'section': passage['section'], 'state': last['state'], 'error': last.get('error'),
                                'check': last['check'], 'draft': last['draft']})
    proposals = []
    for entry in rewrites:
        if entry['draft'] != draft or entry['status'] != 'proposed':
            continue
        result = known.get(entry['to'])
        proposals.append({'review_id': entry['review_id'], 'finding': entry['finding'], 'line': entry['line'],
                          'document': entry['document'], 'round': entry['round'],
                          'label': result.get('label') if result else None,
                          'flagged': result.get('flagged') if result else None})
    summary = [{key: check.get(key) for key in ('id', 'draft', 'date', 'model', 'version', 'state', 'error',
                                                'units', 'estimated_dollars', 'scope')}
               | {'passages': len(check.get('passages', [])), 'unplaced': check.get('unplaced', []),
                  'flagged': sum(bool(p.get('flagged')) for p in check.get('passages', []))}
               for check in checks if check['draft'] == draft]
    return {'draft': draft, 'checks': summary, 'flagged': flagged, 'not_checked': not_checked,
            'proposals': proposals, 'human': human, 'wording': READS_AS}


# The commands.

EXIT = {'complete': 0, 'partial': 1, 'pending': 1, 'failed': 2, 'refused': 2}
NOT_SENT = 'Nothing was sent. To send it, run the same command with --confirm.'


def add_subcommands(sub):
    """Attach pangram-check and pangram-rewrite to a subparser group."""
    p = sub.add_parser('pangram-check', help='Show what a Pangram AI-writing check of a draft would send and cost, '
                                             'and with --confirm send it and record the result')
    p.add_argument('workspace')
    p.add_argument('--draft', help='The draft to check (default: the current draft)')
    p.add_argument('--document', help='The document to check (default: the manuscript)')
    p.add_argument('--section', action='append', default=[], help='Check only this section. Repeat for more')
    p.add_argument('--changed', action='store_true',
                   help='Leave out passages whose exact text already has a stored result')
    p.add_argument('--proposals', metavar='REVIEW_ID', help='Check only the rewrites a pangram-rewrite review '
                                                             'proposes that the author has not rejected')
    p.add_argument('--fetch', metavar='CHECK_ID', help='Read the results of a check that was still running, at '
                                                        'no cost')
    p.add_argument('--model', default=DEFAULT_MODEL, help=f'Pangram model (default: {DEFAULT_MODEL})')
    p.add_argument('--wait', type=int, default=600, help='Seconds to wait for the results (default: 600)')
    p.add_argument('--confirm', action='store_true',
                   help="Send the text to Pangram. Without it nothing leaves this machine")
    p = sub.add_parser('pangram-rewrite', help='Have claude-code rewrite the passages a Pangram check flagged, as '
                                               'proposals the author accepts or rejects. Sends nothing to Pangram')
    p.add_argument('workspace')
    p.add_argument('--draft', help='The draft to rewrite (default: the current draft)')
    p.add_argument('--document', help='The document to rewrite (default: the manuscript)')
    p.add_argument('--section', action='append', default=[], help='Rewrite only this section. Repeat for more')
    p.add_argument('--max-rounds', type=int, default=DEFAULT_ROUNDS,
                   help=f'Rewrites a passage may get before it is left for the author, 1 to {MOST_ROUNDS} '
                        f'(default: {DEFAULT_ROUNDS})')
    p.add_argument('--model', default=REWRITE_MODEL, help=f'claude-code model (default: {REWRITE_MODEL})')
    p.add_argument('--id', help='Review id for the proposals (default: the next ai-rewrite-N)')
    return sub


def check_command(prog, args, *, environ=None, opener=None, sleep=time.sleep, out=None, err=None):
    """Run pangram-check. Without --confirm it makes no network call and needs no key."""
    out, err = out or sys.stdout, err or sys.stderr
    environ = os.environ if environ is None else environ
    try:
        if args.fetch:
            if args.section or args.changed or args.proposals or args.document:
                raise ValueError('--fetch reads a recorded check, so it takes no scope options.')
            client = Pangram(api_key(environ), opener=opener, sleep=sleep)
            draft = args.draft or default_draft(args.workspace)
            record = fetch_check(args.workspace, args.fetch, client, draft=draft, seconds=args.wait)
            print('\n'.join(report_lines(record, draft)), file=out)
            return EXIT[record['state']]
        plan = plan_check(args.workspace, draft=args.draft, document=args.document, sections=args.section,
                          changed=args.changed, proposals=args.proposals)
    except (PangramError, ValueError) as exc:
        print(f'{prog}: {exc}', file=err)
        return 2
    lines = cost_lines(plan)
    if not args.confirm:
        print('\n'.join(lines + ([MISSING_KEY] if not environ.get(KEY_VARIABLE, '').strip() else [])
                        + [NOT_SENT]), file=out)
        return 0
    try:
        client = Pangram(api_key(environ), opener=opener, sleep=sleep)
    except PangramError as exc:
        print(f'{prog}: {exc}', file=err)
        return 2
    print('\n'.join(lines), file=err)
    try:
        record = run_check(args.workspace, plan, client, model=args.model, seconds=args.wait)
    except PangramError as exc:
        print(f'{prog}: nothing was sent: {exc}', file=err)
        return 2
    print('\n'.join(report_lines(record, plan['draft'])), file=out)
    return EXIT[record['state']]


def rewrite_command(prog, args, *, rewriter=None, out=None, err=None):
    """Run pangram-rewrite, then print the cost of re-checking only what it rewrote."""
    out, err = out or sys.stdout, err or sys.stderr
    try:
        rewriter = rewriter or claude_rewriter(model=args.model)
        result = rewrite(args.workspace, rewriter, draft=args.draft, document=args.document,
                         sections=args.section, max_rounds=args.max_rounds, review_id=args.id)
    except ValueError as exc:
        print(f'{prog}: {exc}', file=err)
        return 2
    print('\n'.join(rewrite_lines(result, args.max_rounds)), file=out)
    if result['review_id']:
        plan = plan_check(args.workspace, draft=result['draft'], proposals=result['review_id'])
        command = (f'paper-workbench pangram-check {shlex.quote(str(args.workspace))} --draft {result["draft"]} '
                   f'--proposals {result["review_id"]} --confirm')
        print('\n'.join(['', 'To re-check only the rewritten passages:', *cost_lines(plan), command]), file=out)
    return 1 if any(passage['status'] == 'held' for passage in result['outcome']) else 0
