"""Versioned source edits with a bounded unattended copyediting policy."""
import copy
import difflib
import fcntl
import json
import re
import shutil
import subprocess
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from peerreviewagents import export_draft, read_run, verify_workspace
from peerreviewagents.names import FIX_VERDICTS
from peerreviewagents.problems import problems_from_run
from peerreviewagents.workspace import digest, read_json, save_review, write_json

from .run_view import source_sha256
from .scaffold_import import SPANS, copy_project, import_scaffold, scaffold_spans, span_at
from .source_edits import NATIVE_CITATION, citation_markers, decode_span, encode_span

POLICY = 'conservative-copyedit-v1'
# These transformations are deliberately narrower than arbitrary model edits.
PHRASES = {'in order to': 'to', 'In order to': 'To'}
NUMBER = re.compile(r'(?<![\w.])[+-]?\d+(?:[.,:/-]\d+)*(?:%|\b)')
PROTECTED = re.compile(r'\b(?:not|no|never|may|might|could|can|cannot|must|should|'
                       r'associat(?:e[ds]?|ing|ions?)|causal|causes|'
                       r'significant|nonsignificant)\b', re.I)
SYNTAX = re.compile(r'[#@$`\[\]{}<>_=*\\]|//|/\*|\*/')
# The issue ledger. A draft's ledger holds every problem raised on the drafts before it, one row
# per problem under an id that never changes. LEDGER is frozen into the draft with its manifest,
# so the fix checks made on that draft live beside it in FIX_CHECKS, the problems an engine
# review of that draft raised live beside it in RAISED, and the author's decisions made on that
# draft live beside it in DECIDED, until the next draft freezes them.
LEDGER = 'issue-ledger.json'
FIX_CHECKS = 'fix-checks.json'
RAISED = 'raised-problems.json'
DECIDED = 'decided-problems.json'
# What the author can say about an issue: still open, addressed in the text, or declined.
AUTHOR_STATUSES = ('open', 'addressed', 'declined')
# The longest note and rationale an author's decision keeps, as the viewer takes them.
NOTE_LIMIT, RATIONALE_LIMIT = 4000, 2000
# What a ledger entry keeps of the engine's anchored quote of the checked draft.
DRAFT_EVIDENCE = ('document', 'line', 'end_line', 'page', 'section', 'quote')


def problem_id(raised_on, review_id, key, taken):
    """A problem's id: the draft it was raised on, the review and the review's own id for it.

    ``key`` is None when the review's id for the problem is unusable, and the
    ledger then makes one up. A made-up id, and an id that is already in
    ``taken``, becomes ``ledger-N`` with the first N not taken, so no two rows
    share an id. The id is added to ``taken``.
    """
    wanted, number = f'{raised_on}:{review_id}:{key}' if key else None, 1
    while wanted is None or wanted in taken:
        wanted, number = f'{raised_on}:{review_id}:ledger-{number}', number + 1
    taken.add(wanted)
    return wanted


def evidence_of(finding):
    """The quotes a problem was raised on, each with its document and lines in the draft it was raised on.

    A run's card is one issue, and its evidence is its members. Any other
    finding is its own one quote.
    """
    spans = finding['members'] if isinstance(finding.get('members'), list) else [finding]
    rows = [{key: span.get(key) for key in ('document', 'line', 'end_line', 'quote')} for span in spans
            if isinstance(span, dict) and isinstance(span.get('quote'), str) and span['quote']]
    return [dict(row) for row in dict.fromkeys(tuple(row.items()) for row in rows)]


def ledger_rows(review, decisions, raised_on, paper_id, taken):
    """The rows one review of draft ``raised_on`` adds to the issue ledger, with the author's decisions.

    Each card is one problem. Its key is the review's id for it, an issue id
    for a run's issue, unless the card is numbered by its place, which is no id
    of the review's. ``wording`` is the author's decision on the card's wording,
    and an issue status the author gave the card is the row's first decision,
    made on ``raised_on``. A finding the run's code check threw out is in no
    issue and takes no decision, so it joins as thrown out with no wording.
    ``finding`` keeps the card as the review gave it, for where it sits in that draft.
    """
    rows = []
    annotations = decisions.get('annotations', {})

    def row(finding, key, raised_as, wording, decided):
        return {'id': problem_id(raised_on, review['id'], key, taken), 'raised_on': raised_on,
                'review_id': review['id'], 'source_id': key, 'paper_id': paper_id, 'raised_as': raised_as,
                'title': finding.get('title'), 'category': finding.get('category'),
                'statement': finding.get('comment'), 'severity': finding.get('severity'),
                'evidence': evidence_of(finding), 'wording': wording, 'decisions': decided, 'fix_checks': [],
                'finding': finding}

    for finding in review['findings']:
        note = annotations.get(finding['id'])
        decided = [{'draft': raised_on, 'status': note.get('issue_status', 'open'),
                    'note': note.get('author_comment', ''), 'rationale': note.get('rationale', '')}] if note else []
        key = finding['id'] if finding.get('decidable') is not False else None
        rows.append(row(finding, key, 'copyedit' if finding.get('category') == 'copyedit' else 'problem',
                        decisions['items'].get(finding['id'], 'proposed'), decided))
    check = review['run']['code_check'] if 'run' in review else None
    for item in check['thrown_out'] if check else []:
        rows.append(row(item, item['id'], 'thrown_out', None, []))
    return rows


def latest_decision(row):
    """The author's latest decision on a problem, made on the latest draft that took one, or None."""
    return row['decisions'][-1] if row['decisions'] else None


def problem_status(row):
    """Where a problem stands, read from its row: the row itself never says.

    A finding the code check threw out stays thrown out, and a copyedit has no
    scientific status. A problem the author's latest decision declined is
    declined. Otherwise it is fixed when the latest verdict of a check of a
    later draft says so, and open until then. A check that did not reach the
    problem gave it no verdict.
    """
    if row['raised_as'] == 'thrown_out':
        return 'thrown_out'
    if row['raised_as'] == 'copyedit':
        return 'not_applicable'
    decision = latest_decision(row)
    if decision and decision['status'] == 'declined':
        return 'declined'
    verdicts = [check['verdict'] for check in row['fix_checks'] if check['verdict']]
    if verdicts and verdicts[-1] == 'fixed':
        return 'fixed'
    return 'open'


def checked_on(row, draft):
    """Whether a fix check of draft ``draft`` gave this problem a verdict."""
    return any(check['draft'] == draft and check['verdict'] for check in row['fix_checks'])


def ledger_view(ledger):
    """The ledger as the viewer and the fix check read it: each row with its status."""
    return [{**row, 'status': problem_status(row)} for row in ledger]


def author_reply(row):
    """What the author's latest decision on a problem says, the note and then the rationale, or None."""
    decision = latest_decision(row)
    parts = [text.strip() for text in (decision['note'], decision['rationale']) if text.strip()] if decision else []
    return '\n\n'.join(parts) or None


def open_problems(ledger, draft=None):
    """The open problems, as the engine's fix check of a later draft takes them: its --problems file.

    Each quote's line is a line of the draft the problem was raised on, so
    only the document and the quote go. With ``draft``, a problem a check of
    that draft already gave a verdict is left out, as the same text has
    nothing new to show a second check, and so is a problem a review of that
    draft raised, as that draft is the text it was raised on.
    """
    return [{'id': row['id'], 'statement': row['statement'], 'severity': row['severity'],
             'evidence': [{'document': span['document'], 'quote': span['quote']} for span in row['evidence']],
             'author_reply': author_reply(row)} for row in ledger
            if problem_status(row) == 'open' and not (draft and (checked_on(row, draft) or row['raised_on'] == draft))]


def apply_fix_checks(ledger, draft, entries):
    """The ledger with the fix check entries of draft ``draft`` added to the problems they name.

    An entry is one problem's line in one engine fix check, as
    ``fix_check_entries`` writes it: the problem's ``id``, the ``run`` and the
    ``date``, a ``verdict`` from the engine's FIX_VERDICTS, or None for a
    problem the check did not reach with the ``reason``, and what a verdict
    rests on. Each entry must name a problem that is open, with no verdict
    from an earlier check of the same draft. The ledger passed in is not changed.
    """
    rows = copy.deepcopy(ledger)
    by_id = {row['id']: row for row in rows}
    for entry in entries:
        row = by_id.get(entry.get('id'))
        if row is None:
            raise ValueError(f'A fix check names no problem in the ledger: {entry.get("id")!r}')
        if problem_status(row) != 'open':
            raise ValueError(f'Problem {entry["id"]} is {problem_status(row)}, so it takes no fix check')
        if checked_on(row, draft):
            raise ValueError(f'Problem {entry["id"]} already has a verdict from a check of draft {draft}')
        if entry.get('verdict') is not None and entry['verdict'] not in FIX_VERDICTS:
            raise ValueError(f'A fix check verdict is one of {", ".join(FIX_VERDICTS)}, not {entry.get("verdict")!r}')
        if not isinstance(entry.get('reason'), str) or (entry['verdict'] is None and not entry['reason']):
            raise ValueError(f'Problem {entry["id"]} has no verdict from the check, and the entry does not say why')
        row['fix_checks'].append(checked(draft, entry))
    return rows


def checked(draft, entry):
    """One fix check entry as a row keeps it: the draft checked and what the check found."""
    return {'draft': draft, **{key: value for key, value in entry.items() if key != 'id'}}


def fix_check_entries(check, date):
    """One ledger entry for each problem an engine fix check was given, from what ``read_fix_check`` returned.

    A problem with a verdict keeps what the verdict rests on, under the
    engine's own names: its ``basis``, the anchored passage of the checked
    draft as ``evidence``, or None, whether each quote it was raised on is
    still ``present`` in that draft, the searches, the reason and the
    checker's note. A problem with no verdict is entered as not checked, with
    ``verdict`` None and the engine's reason: past the check's cap, or dealt to
    a lane that stopped. ``lane`` is the checker's seat, or '' for a problem
    dealt to none. The engine writes a row with both for every problem it left
    with no verdict, and a check missing one is refused rather than given a
    cause the engine did not write.

    Every entry also says what was wrong with the check as a whole, so no
    verdict reads as one from a clean check: ``check_incomplete`` is why the
    check left problems with no verdict, and ``read_failed`` is why the reader
    did not read the checked draft's pages, so the check read the converter's
    text. Each is '' for a check it does not apply to.
    """
    given = [str(problem['id']) for problem in check['problems']]
    if not given:
        raise ValueError(f'The fix check at {check["run"]} names no problem it was given')
    answered = {}
    for row in check['checks']:
        if str(row['problem_id']) not in given:
            raise ValueError(f'The fix check at {check["run"]} answered problem {row["problem_id"]}, '
                             'which it was not given')
        answered[str(row['problem_id'])] = row
    unchecked = {str(row['id']): row for row in check['unchecked']}
    whole = {'check_incomplete': check_incomplete(check), 'read_failed': fix_check_unread(check)}
    entries = []
    for problem in given:
        entry = {'id': problem, 'run': check['run'], 'date': date, 'verdict': None, 'basis': '',
                 'evidence': None, 'old_evidence': [], 'searches': [], 'reason': '', 'note': '', 'lane': '',
                 **whole}
        row = answered.get(problem)
        if row is None:
            if problem not in unchecked:
                raise ValueError(f'The fix check at {check["run"]} has no verdict on problem {problem} '
                                 'and no row saying why')
            entry.update(lane=unchecked[problem]['lane'] or '', reason=unchecked[problem]['reason'])
        else:
            quoted = row['draft_evidence']
            entry.update(verdict=row['verdict'], basis=row['basis'], lane=row.get('slot') or '',
                         evidence={field: quoted.get(field) for field in DRAFT_EVIDENCE} if quoted else None,
                         old_evidence=[{'document': old['document'], 'quote': old['quote'],
                                        'present': old['in_new_draft']['present']} for old in row['old_evidence']],
                         searches=list(row['searches']), reason=row['reason'], note=row['note'])
        entries.append(entry)
    return entries


def check_incomplete(check):
    """Why a fix check left problems with no verdict, in the engine's words, or '' for one that answered them all."""
    if not check['incomplete']:
        return ''
    if not check['incomplete_reason']:
        raise ValueError(f'The fix check at {check["run"]} is incomplete and does not say why')
    return check['incomplete_reason']


def fix_check_unread(check):
    """Why the reader of a fix check did not read the checked draft's pages, or '' when it did.

    ``read_fix_check``'s ``read`` is the engine's record of the Read stage, or
    None for a check that had none. A reader that failed left the draft sealed
    as converted, and the check went on from the converter's text.
    """
    read = check['read']
    if not read or not read['reader_failed']:
        return ''
    if not read['reason']:
        raise ValueError(f'The reader of the fix check at {check["run"]} failed and the check does not say why')
    return read['reason']


def ledger_of(folder):
    """A draft's issue ledger: the rows frozen into it and the problems its own reviews raised.

    Each row takes the fix checks and the author's decisions recorded on the
    draft since, which were checked when they were recorded. A decision made
    after a fix check of the same draft can decline a problem that check took,
    so the two are joined here as they were recorded, not checked again.
    """
    folder = Path(folder)
    rows = read_json(folder / LEDGER) if (folder / LEDGER).exists() else []
    if (folder / RAISED).exists():
        rows = [*rows, *read_json(folder / RAISED)['rows']]
    by_id = {row['id']: row for row in rows}
    if (folder / FIX_CHECKS).exists():
        record = read_json(folder / FIX_CHECKS)
        for entry in record['checks']:
            by_id[entry['id']]['fix_checks'].append(checked(record['draft'], entry))
    if (folder / DECIDED).exists():
        record = read_json(folder / DECIDED)
        for problem, decision in record['decisions'].items():
            by_id[problem]['decisions'].append({'draft': record['draft'], **decision})
    return rows


def record_fix_checks(root, draft, check, date=None):
    """Record one engine fix check of the current draft in its ledger, and return the ledger.

    ``check`` is what the engine's ``read_fix_check`` returned for the run.
    Only a complete check that was read whole, with every session on the model
    it was assigned, is recorded. A blocked or stopped run, one with a file the
    reading could not read, or one where a session ran another model changes
    nothing, and the ValueError says why. The engine names both kinds in
    ``file_problems``. A run whose ``stopped`` says why it
    stopped is refused by its status alone, because ``check-fixes`` prints
    ``stopped`` once beside the rows that point at it. Every problem it was given must be
    open with no verdict from an earlier check of this draft, and a run is
    recorded once. A draft can take several checks, and the next draft made
    from it carries them all in its own ledger.
    """
    if not check['complete']:
        cause = f' ({check["cause"]})' if check['cause'] and not check['stopped'] else ''
        raise ValueError(f'The fix check at {check["run"]} is {check["status"]}{cause}, and only a complete '
                         'check is recorded.')
    if check['file_problems']:
        raise ValueError(f'The fix check at {check["run"]} is not recorded: '
                         + ', and '.join(problem.rstrip('.') for problem in check['file_problems']) + '.')
    entries = fix_check_entries(check, date or datetime.now(timezone.utc).date().isoformat())
    with revision_lock(root):
        if head(root)['revision_id'] != draft:
            raise ValueError('Record fix checks on the current draft')
        folder, _ = snapshot(root, draft)
        path = folder / FIX_CHECKS
        record = read_json(path) if path.exists() else {'draft': draft, 'checks': []}
        if any(entry['run'] == check['run'] for entry in record['checks']):
            raise ValueError(f'The fix check at {check["run"]} is already recorded on draft {draft}.')
        apply_fix_checks(ledger_of(folder), draft, entries)
        write_json(path, {'draft': draft, 'checks': [*record['checks'], *entries]})
    return ledger_of(folder)


def run_key(name, taken):
    """The name a run's problems carry in their ids: its folder's name as an id, made unique among ``taken``."""
    key = re.sub(r'[^a-z0-9_-]+', '-', name.lower()).strip('-')[:40] or 'run'
    wanted, number = key, 2
    while wanted in taken:
        wanted, number = f'{key}-{number}', number + 1
    return wanted


def raised_rows(run, problems, draft, paper_id, key, taken):
    """The ledger rows of the problems one engine review of draft ``draft`` raised.

    ``run`` is what the engine's ``read_run`` returned and ``problems`` what
    its ``problems_from_run`` returned for the same run. Each problem is one
    open row under the id ``draft:key:issue id``, with the issue's name and
    category, and the issue as the run gave it in ``finding``. The lines of a
    quote are lines of the manuscript the engine imported from the PDF, not
    of the draft's own source, so each quote keeps its document and no line.
    """
    issues = {str(issue['id']): issue for issue in run['issues']}
    rows = []
    for problem in problems['problems']:
        issue = issues[problem['id']]
        rows.append({'id': problem_id(draft, key, problem['id'], taken), 'raised_on': draft, 'review_id': key,
                     'source_id': problem['id'], 'paper_id': paper_id, 'raised_as': 'problem',
                     'title': issue['name'], 'category': issue['category'], 'statement': problem['statement'],
                     'severity': problem['severity'],
                     'evidence': [{'document': span['document'], 'line': None, 'end_line': None,
                                   'quote': span['quote']} for span in problem['evidence']],
                     'wording': None, 'decisions': [], 'fix_checks': [], 'finding': issue})
    return rows


def record_problems(root, run, date=None):
    """Add the problems one finished engine review of the current draft raised to its ledger.

    ``run`` is the run folder, read only through the engine's ``read_run`` and
    ``problems_from_run``. Only a complete review is taken, and only when the
    PDF it read is the current draft's built PDF, by hash. Anything else
    raises ValueError with the reason and changes nothing. A complete review
    that is not publishable, such as an author's own check with no editor,
    is taken with the engine's reasons kept beside it. Each problem is a new
    open row, matched to no earlier row, as every review is a fresh panel.
    A run already added to this draft adds nothing. Returns the draft, the
    run folder, the ids added, how many of the run's issues the problems file
    left out, why the run is not publishable, and whether it was added before.
    """
    review = read_run(run)
    where = review['run']
    if not review['complete']:
        cause = f' ({review["cause"]})' if review['cause'] else ''
        raise ValueError(f'The review at {where} is {review["status"]}{cause}, and only a finished review '
                         'adds problems to a ledger.')
    with tempfile.TemporaryDirectory() as scratch:
        # The engine writes the problems file beside the review by default, and the run folder stays as it was.
        problems = problems_from_run(where, Path(scratch) / 'problems.json')
    read = review['identity']['source_sha256']
    with revision_lock(root):
        draft = head(root)['revision_id']
        folder, paper = snapshot(root, draft)
        path = folder / RAISED
        record = read_json(path) if path.exists() else {'draft': draft, 'runs': [], 'rows': []}
        if any(entry['run'] == where for entry in record['runs']):
            return {'draft': draft, 'run': where, 'added': [], 'left_out': 0, 'not_publishable_reasons': [],
                    'already': True}
        pdf = folder / 'artifacts' / 'paper.pdf'
        if not pdf.is_file():
            raise ValueError(f'Draft {draft} has no built PDF, so no review can be shown to be of it.')
        built = digest(pdf.read_bytes())
        if not read:
            raise ValueError(f'The review at {where} does not record the hash of the PDF it read, so it cannot '
                             f'be shown to be of draft {draft}.')
        if read != built:
            raise ValueError(f'The review at {where} is of another PDF than draft {draft}: it read '
                             f'{review["identity"]["pdf"] or "a PDF"} with hash {read[:12]}, and the PDF of '
                             f'draft {draft} has hash {built[:12]}.')
        key = run_key(Path(where).name, {entry['review_id'] for entry in record['runs']})
        rows = raised_rows(review, problems, draft, paper.paper_id, key, {row['id'] for row in ledger_of(folder)})
        entry = {'run': where, 'review_id': key, 'date': date or datetime.now(timezone.utc).date().isoformat(),
                 'pdf_sha256': built, 'added': len(rows), 'left_out': len(review['issues']) - len(rows),
                 'not_publishable_reasons': review['not_publishable_reasons']}
        write_json(path, {'draft': draft, 'runs': [*record['runs'], entry], 'rows': [*record['rows'], *rows]})
    return {'draft': draft, 'run': where, 'added': [row['id'] for row in rows], 'left_out': entry['left_out'],
            'not_publishable_reasons': entry['not_publishable_reasons'], 'already': False}


#: Why a problem in each settled status takes no decision, as ``decide`` says it.
SETTLED = {'fixed': 'is fixed, as a fix check found',
           'thrown_out': 'was thrown out by the code check',
           'not_applicable': 'is a copyedit, which has no scientific status'}


def decide(root, problem, status, rationale=None, note=None):
    """Record the author's decision on one problem in the current draft's ledger, and return its row.

    ``status`` is one of AUTHOR_STATUSES, and any status but open needs a
    rationale, as in the viewer. Any problem that is open or declined takes
    a decision, whichever draft raised it, so a problem a fix check found not
    fixed is decided again on the draft that check read. The decision records
    the draft it was made on, and the decisions made on earlier drafts stay
    on the row. A second decision on the same draft replaces the first, and
    a rationale or a note left as None keeps the one the first gave. A
    problem that is fixed, thrown out or a copyedit takes none, and the
    ValueError says why.
    """
    if status not in AUTHOR_STATUSES:
        raise ValueError(f'A decision is one of {", ".join(AUTHOR_STATUSES)}, not {status!r}.')
    with revision_lock(root):
        draft = head(root)['revision_id']
        folder, _ = snapshot(root, draft)
        row = next((row for row in ledger_of(folder) if row['id'] == problem), None)
        if row is None:
            raise ValueError(f'The ledger of draft {draft} has no problem {problem}.')
        if problem_status(row) in SETTLED:
            raise ValueError(f'Problem {problem} {SETTLED[problem_status(row)]}, so it takes no decision.')
        path = folder / DECIDED
        record = read_json(path) if path.exists() else {'draft': draft, 'decisions': {}}
        earlier = record['decisions'].get(problem, {'note': '', 'rationale': ''})
        decision = {'status': status, 'note': earlier['note'] if note is None else note,
                    'rationale': earlier['rationale'] if rationale is None else rationale}
        if len(decision['note']) > NOTE_LIMIT:
            raise ValueError(f'A note is at most {NOTE_LIMIT} characters.')
        if len(decision['rationale']) > RATIONALE_LIMIT:
            raise ValueError(f'A rationale is at most {RATIONALE_LIMIT} characters.')
        if status != 'open' and not decision['rationale'].strip():
            raise ValueError('An addressed or declined problem needs a rationale.')
        record['decisions'][problem] = decision
        write_json(path, record)
    return next(row for row in ledger_view(ledger_of(folder)) if row['id'] == problem)


def valid_id(value):
    if not isinstance(value, str) or not re.fullmatch(r'[a-z0-9_-]{1,50}', value):
        raise ValueError('Invalid revision ID')
    return value


@contextmanager
def revision_lock(root):
    with (Path(root) / '.revision.lock').open('a') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def head(root):
    path = Path(root) / 'revision-head.json'
    return read_json(path) if path.exists() else {'revision_id': 'original', 'version': 0}


def snapshot(root, revision_id='original'):
    valid_id(revision_id)
    root = Path(root).resolve()
    path = root if revision_id == 'original' else root / 'revisions' / revision_id
    if path.is_symlink() or not path.resolve().is_relative_to(root):
        raise ValueError('Revision path escapes workspace')
    return path, verify_workspace(path)


def safety_reasons(quote, replacement, *, literal=False):
    reasons = []
    if NUMBER.findall(quote) != NUMBER.findall(replacement):
        reasons.append('Numerical values or their order changed')
    protected = lambda text: [
        'association' if term.lower().startswith('associat') else term.lower()
        for term in PROTECTED.findall(text)
    ]
    if protected(quote) != protected(replacement):
        reasons.append('A qualification, negation, or inference term changed')
    if (not literal and SYNTAX.search(replacement)) or '\n' in replacement or '\r' in replacement:
        reasons.append('Replacement contains source markup or a paragraph boundary')
    return reasons


def source_spans(paper):
    """Where each piece of a scaffold draft is in its source, or ``{}`` for a manuscript with none."""
    if not (Path(paper.folder) / SPANS).is_file():
        return {}
    return scaffold_spans(paper.folder, paper)


def editable_entry(spans, finding):
    """The editable source span an anchored one-line finding sits in, or ``None``."""
    if finding.get('placement') != 'anchored' or finding.get('line') != finding.get('end_line'):
        return None
    entry = span_at(spans, finding.get('document'), finding['line'])
    return entry if entry and entry.get('editable') else None


def automation_decisions(paper, review, max_edits=10):
    """Classifying an edit as copyediting never authorizes it by itself."""
    if type(max_edits) is not int or not 0 <= max_edits <= 100:
        raise ValueError('Edit limit must be between 0 and 100')
    spans = source_spans(paper)
    decisions = {'paper_id': paper.paper_id, 'review_id': review['id'],
                 'revision': 0, 'items': {}, 'policy': POLICY, 'assessments': {}}
    used = []
    for finding in review['findings']:
        reasons = []
        entry = editable_entry(spans, finding)
        if finding.get('category') != 'copyedit' or finding['kind'] != 'edit':
            reasons.append('Scientific and unclassified findings remain open')
        elif entry is None:
            reasons.append('No editable native source anchor')
        else:
            line = paper.line_text(finding['line'], finding['document'])
            anchor, replacement = finding['anchor_text'], finding['replacement']
            reasons.extend(edit_safety_reasons(entry, finding, line))
            start, end = finding['start'], finding['end']
            boundaries = ((start == 0 or not line[start - 1].isalnum())
                          and (end == len(line) or not line[end].isalnum()))
            if not (anchor in PHRASES and PHRASES[anchor] == replacement and boundaries):
                reasons.append('Outside the automatic language policy')
            if anchor == replacement:
                reasons.append('No text change')
            place = (finding['document'], finding['line'])
            if any(where == place and left < end and start < right for where, left, right in used):
                reasons.append('Overlaps an earlier selected edit')
            if len(used) >= max_edits:
                reasons.append('Automatic edit limit reached')
        accepted = not reasons
        decisions['items'][finding['id']] = 'accepted' if accepted else 'proposed'
        decisions['assessments'][finding['id']] = {'action': 'apply' if accepted else 'hold', 'reasons': reasons}
        if accepted:
            used.append(((finding['document'], finding['line']), finding['start'], finding['end']))
    return decisions


def edit_safety_reasons(entry, finding, line):
    """Validate prose and preserve citation tokens even across partial quotes.

    ``line`` is the manuscript line the finding is anchored on, and the finding's
    ``anchor_text`` is what it replaces there.
    """
    anchor, replacement = finding['anchor_text'], finding['replacement']
    if entry.get('encoding') == 'json-string':
        reasons = safety_reasons(anchor, replacement, literal=True)
    else:
        reasons = safety_reasons(NATIVE_CITATION.sub('', anchor), NATIVE_CITATION.sub('', replacement))
    revised = line[:finding['start']] + replacement + line[finding['end']:]
    if citation_markers(line) != citation_markers(revised):
        reasons.append('Citation markers or their order changed')
    return reasons


def copyedit_proposals(paper):
    """Offline proposals exercise the same path used by agent suggestions."""
    findings = []
    for document, entries in source_spans(paper).items():
        for entry in entries:
            if not entry['editable']:
                continue
            number = entry['lines'][0]
            text = paper.line_text(number, document)
            for phrase, replacement in PHRASES.items():
                if replacement and text.count(phrase) == 1 and re.search(r'\b' + re.escape(phrase) + r'\b', text):
                    findings.append({'category': 'copyedit', 'kind': 'edit', 'document': document,
                                     'line': number, 'quote': phrase, 'replacement': replacement,
                                     'title': 'Simplify phrasing', 'comment': 'Use a shorter equivalent expression.',
                                     'evidence_lines': [number]})
    return {'paper_id': paper.paper_id, 'source_sha256': source_sha256(paper),
            'summary': 'Conservative local copyediting', 'findings': findings, 'limitations': [
                'This pass does not assess scientific correctness or resolve review concerns.']}


def source_offset(value, line, offset):
    """The offset in a piece's source text of an offset in the line it renders as.

    The line is the source text with each whitespace run folded to one space, so
    a word maps to itself and a folded space maps to the whole run it stands for:
    an offset at its start to the start of the run, one at its end to the end.
    """
    position = 0
    for token in re.finditer(r'\S+', value):
        width = token.end() - token.start()
        if position <= offset <= position + width:
            return token.start() + offset - position
        position += width + 1
    if offset == 0:
        return 0
    raise ValueError('Edit offset is outside the line it is anchored on')


def revised_source(value, line, findings):
    """A piece's source text with the accepted edits to its line applied, in source offsets."""
    if ' '.join(value.split()) != line:
        raise ValueError('Native source anchor is stale')
    revised = value
    for finding in sorted(findings, key=lambda item: item['start'], reverse=True):
        start, end = source_offset(value, line, finding['start']), source_offset(value, line, finding['end'])
        revised = revised[:start] + finding['replacement'] + revised[end:]
    return revised


def source_files(folder):
    """Each file of a source folder by its path in the folder, as POSIX text."""
    folder = Path(folder)
    return {path.relative_to(folder).as_posix(): path for path in sorted(folder.rglob('*')) if path.is_file()}


def source_patch(before, after):
    """A unified diff from one source folder to another, with a changed binary file named as changed."""
    old, new = source_files(before), source_files(after)
    lines = []
    for name in sorted(old.keys() | new.keys()):
        was = old[name].read_bytes() if name in old else None
        now = new[name].read_bytes() if name in new else None
        if was == now:
            continue
        left, right = 'before/' + name if was is not None else '/dev/null', 'after/' + name if now is not None else '/dev/null'
        try:
            texts = [(data or b'').decode('utf-8').splitlines(True) for data in (was, now)]
        except UnicodeDecodeError:
            lines.append(f'Binary files {left} and {right} differ\n')
            continue
        # An empty file added or removed has no line to diff, so its header alone says so.
        diff = list(difflib.unified_diff(*texts, fromfile=left, tofile=right)) or [f'--- {left}\n', f'+++ {right}\n']
        lines.extend(line if line.endswith('\n') else line + '\n\\ No newline at end of file\n' for line in diff)
    return ''.join(lines)


def publish_draft(root, revision_id, expected_head, edit, *, build=True):
    """Publish the next draft of a Paper Scaffold workspace from new source, and return its revision record.

    ``edit(parent, paper, project)`` is given the folder and the manuscript of
    the current draft and writes the new draft's source into ``project``, a
    folder that does not exist yet. It returns ``source``, words naming where
    the source came from, ``rows``, the problems the change adds to the
    ledger, ``records``, the JSON files written beside the draft by name,
    ``fields`` of the revision record, and ``check(folder, base)``, run on the
    reimported draft before it is published, or None. The new draft freezes
    the current draft's whole ledger, its problems, fix checks and decisions,
    with the rows added, and keeps ``changes.patch``, the diff from the current
    draft's source, and the PDF typst built from its source. Nothing is
    published, and the current draft stays current, when the source is the
    current draft's file for file or when the build fails, and the ValueError
    says why.
    """
    root = Path(root).resolve()
    valid_id(revision_id)
    if revision_id == 'original':
        raise ValueError('The original cannot be replaced')
    with revision_lock(root):
        if head(root) != expected_head:
            raise ValueError('Draft changed. Re-read the current revision before applying edits.')
        draft = expected_head['revision_id']
        parent, paper = snapshot(root, draft)
        if not (parent / 'scaffold').is_dir() or not (parent / SPANS).is_file():
            raise ValueError('Native source edits require an imported Paper Scaffold project')
        target = root / 'revisions' / revision_id
        if target.exists():
            raise ValueError('Revision ID already exists')
        target.parent.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='.revision-', dir=root) as temp:
            stage = Path(temp)
            project = stage / 'project'
            change = edit(parent, paper, project)
            same = {name: digest(path.read_bytes()) for name, path in source_files(parent / 'scaffold').items()}
            if {name: digest(path.read_bytes()) for name, path in source_files(project).items()} == same:
                raise ValueError(f'Nothing changed: the source from {change["source"]} is the source of draft '
                                 f'{draft}, file for file, so no draft was made.')
            build_result = {'pdf': 'not_requested'}
            if build:
                result = subprocess.run(['typst', 'compile', '--root', str(project),
                    str(project / 'paper.typ'), str(stage / 'paper.pdf')],
                    capture_output=True, text=True, timeout=120)
                if result.returncode:
                    raise ValueError('Draft compilation failed. Current draft preserved. ' + result.stderr[-1500:])
                build_result = {'pdf': 'built', 'compiler': subprocess.run(['typst', '--version'],
                    capture_output=True, text=True, check=True).stdout.strip(), 'warnings': result.stderr}
            # The parent's problems keep their ids, the checks made on the parent and the decisions made on it.
            ledger = [*ledger_of(parent), *change['rows']]
            patch = source_patch(parent / 'scaffold', project)
            metadata = {'id': revision_id, 'parent': draft, 'parent_paper_id': paper.paper_id, 'paper_id': None,
                        **change['fields'], 'build': build_result}

            def carry(folder, paper_id):
                # The revision's own records sit beside its base, so its manifest covers them.
                metadata['paper_id'] = paper_id
                for name, value in change['records'].items():
                    write_json(folder / name, value)
                write_json(folder / LEDGER, ledger)
                (folder / 'changes.patch').write_text(patch, encoding='utf-8')
                write_json(folder / 'revision.json', metadata)
                if build:
                    (folder / 'artifacts').mkdir()
                    shutil.copyfile(stage / 'paper.pdf', folder / 'artifacts' / 'paper.pdf')

            output = stage / 'workspace'
            import_scaffold(project, output, title=paper.title, prepare=carry, check=change['check'])
            verify_workspace(output)
            output.rename(target)
        write_json(root / 'revision-head.json', {'revision_id': revision_id, 'version': expected_head['version'] + 1})
        return metadata


def revise(root, project, revision_id):
    """Make the next draft from the author's edited Paper Scaffold project, and return its revision record.

    A draft's own ``scaffold/`` is frozen by its manifest, so the edits are
    made in ``project``, the author's project folder outside the workspace,
    by hand or by an agent. Its source is copied as ``import-scaffold`` copies
    it, built with typst and published by ``publish_draft`` as the draft after
    the current one. Nothing is made, and the ValueError says why, when the
    project and the workspace overlap, when the project's source is the
    current draft's file for file, or when the build fails.
    """
    root, source = Path(root).resolve(), Path(project).resolve()
    if source == root or source.is_relative_to(root) or root.is_relative_to(source):
        raise ValueError(f'The project {source} and the workspace {root} overlap. Revise from the project folder '
                         'the workspace was imported from, outside the workspace.')
    if not (source / 'paper.typ').is_file():
        raise ValueError(f'{source} is not a Paper Scaffold project: it has no paper.typ.')

    def edited(parent, paper, folder):
        copy_project(source, folder)
        return {'source': str(source), 'rows': [], 'records': {}, 'fields': {'edited_from': str(source)},
                'check': None}

    return publish_draft(root, revision_id, head(root), edited)


def create_revision(root, review, decisions, revision_id, expected_head, *, build=True):
    """Publish the next draft with a review's accepted edits applied to the current draft's source.

    ``review`` is a review of the draft ``expected_head`` names and
    ``decisions`` the author's decisions on it. Each accepted edit must sit in
    an editable source span and pass the safety checks, and the reimported
    draft must read as the review's approved text projection. The review's
    problems join the ledger with the decisions made on them, and
    ``publish_draft`` does the rest.
    """
    if decisions.get('review_id') != review['id']:
        raise ValueError('Decisions belong to another review')

    def edited(parent, paper, project):
        package = export_draft(paper, review, decisions)
        accepted = [f for f in review['findings'] if decisions['items'].get(f['id']) == 'accepted']
        if not accepted:
            raise ValueError('No accepted edits to publish')
        spans = source_spans(paper)
        shutil.copytree(parent / 'scaffold', project)
        pieces = {}
        for finding in accepted:
            entry = editable_entry(spans, finding)
            if entry is None:
                raise ValueError('This passage has no editable native source span')
            line = paper.line_text(finding['line'], finding['document'])
            reasons = edit_safety_reasons(entry, finding, line)
            if reasons:
                raise ValueError('Edit requires a source-aware scientific revision: ' + '. '.join(reasons))
            key = (finding['document'], entry['lines'][0])
            pieces.setdefault(key, (entry, []))[1].append(finding)
        edits = {}
        for (document, number), (entry, findings) in pieces.items():
            file = project / entry['file']
            if file.is_symlink() or not file.resolve().is_relative_to(project.resolve()):
                raise ValueError('Source path escapes draft')
            raw = file.read_bytes()
            if digest(raw) != entry['file_sha256']:
                raise ValueError('Native source anchor is stale')
            line = paper.line_text(number, document)
            revised_text = revised_source(decode_span(raw.decode('utf-8'), entry), line, findings)
            if citation_markers(line) != citation_markers(' '.join(revised_text.split())):
                raise ValueError('Combined edits changed citation markers or their order')
            edits.setdefault(entry['file'], []).append((entry['start'], entry['end'],
                                                        encode_span(revised_text, entry)))
        for name, pending in edits.items():
            file = project / name
            revised = file.read_bytes().decode('utf-8')
            ordered = sorted(pending)
            if any(a[1] > b[0] for a, b in zip(ordered, ordered[1:])):
                raise ValueError('Source edits overlap across pieces')
            for start, end, replacement in reversed(ordered):
                revised = revised[:start] + replacement + revised[end:]
            file.write_bytes(revised.encode('utf-8'))

        def approved(folder, updated):
            if updated.documents != package['proposed_documents']:
                raise ValueError('Reimported source differs from the approved text projection. Current draft preserved.')

        # This review's problems join the ledger under ids none of the current draft's problems has.
        rows = ledger_rows(review, decisions, expected_head['revision_id'], paper.paper_id,
                           {row['id'] for row in ledger_of(parent)})
        return {'source': f'the accepted edits of review {review["id"]}', 'rows': rows,
                'records': {'review-package.json': package},
                'fields': {'applied_findings': [f['id'] for f in accepted],
                           'policy': decisions.get('policy', 'explicit_decisions'),
                           'limitations': ['Mechanical checks cannot prove that an edit preserves scientific meaning.']},
                'check': approved}

    return publish_draft(root, revision_id, expected_head, edited, build=build)


def checkout(root, revision_id, expected_head):
    """Rollback changes the active pointer and preserves every draft."""
    with revision_lock(root):
        if head(root) != expected_head:
            raise ValueError('Draft changed before rollback')
        snapshot(root, revision_id)
        value = {'revision_id': revision_id, 'version': expected_head['version'] + 1}
        write_json(Path(root) / 'revision-head.json', value)
        return value


def run_loop(root, run_id, *, max_rounds=2, max_edits=10, provider=None, build=True):
    """A durable boundary for agents, with an offline provider by default.

    A provider accepts the current paper and returns a source-bound review.
    A provider that calls a model owns that call's budget.
    This function never starts a model or executes manuscript analysis code.
    """
    valid_id(run_id)
    valid_id(f'{run_id}-r5')
    if type(max_rounds) is not int or not 1 <= max_rounds <= 5:
        raise ValueError('Round limit must be between 1 and 5')
    if type(max_edits) is not int or not 1 <= max_edits <= 100:
        raise ValueError('Edit limit must be between 1 and 100')
    path = Path(root) / 'revision-runs' / run_id
    path.mkdir(parents=True, exist_ok=False)
    state = {'id': run_id, 'policy': POLICY, 'max_rounds': max_rounds, 'max_edits': max_edits,
             'rounds': [], 'status': 'running', 'provider': 'external' if provider else 'offline'}
    write_json(path / 'run.json', state)
    used = 0
    seen = set()
    try:
        for round_number in range(1, max_rounds + 1):
            current_head = head(root)
            current_root, paper = snapshot(root, current_head['revision_id'])
            sha = source_sha256(paper)
            if sha in seen:
                state['status'] = 'cycle_detected'
                break
            seen.add(sha)
            request = {'round': round_number, 'head': current_head, 'paper_id': paper.paper_id,
                       'source_sha256': sha, 'remaining_edits': max_edits - used}
            write_json(path / f'{round_number}-request.json', request)
            response = (provider or copyedit_proposals)(copy.deepcopy(paper))
            if response.get('paper_id') != paper.paper_id or response.get('source_sha256') != sha:
                raise ValueError('Agent review is not bound to the current draft')
            write_json(path / f'{round_number}-response.json', response)
            review = save_review(current_root, response, f'{run_id}-r{round_number}')
            decisions = automation_decisions(paper, review, max_edits - used)
            write_json(current_root / 'decisions' / f'{review["id"]}.json', decisions)
            write_json(path / f'{round_number}-decisions.json', decisions)
            count = sum(v == 'accepted' for v in decisions['items'].values())
            entry = {**request, 'applied': count, 'held': len(review['findings']) - count}
            state['rounds'].append(entry)
            if not count:
                state['status'] = 'no_eligible_edits'
                break
            revision_id = valid_id(f'{run_id}-{round_number}')
            entry['revision'] = create_revision(root, review, decisions, revision_id, current_head, build=build)
            used += count
            write_json(path / 'run.json', state)
            if used >= max_edits:
                state['status'] = 'edit_limit'
                break
        else:
            state['status'] = 'round_limit'
    except Exception as exc:
        state['status'] = 'failed'
        state['error'] = str(exc)
        raise
    finally:
        state['applied_edits'] = used
        state['final_head'] = head(root)
        write_json(path / 'run.json', state)
    return state
