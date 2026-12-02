"""The Pangram check and the rewrite loop, against canned answers. No test reaches the network or runs a model."""
import contextlib
import http.client
import io
import json
import os
import re
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from peerreviewagents import verify_workspace
from peerreviewagents.workspace import read_json, write_json

import manuscripts
from paper_workspace import ai_detection as ai
from paper_workspace.__main__ import build_parser, main
from paper_workspace.scaffold_import import import_scaffold
from paper_workspace.server import make_server

FIXTURE = Path(__file__).parent / 'fixtures/scaffold-revision'
KEY = 'pg-test-key-0123456789'
OPENING = 'We counted 12 widgets on the bench before the first run.'
INTRO = 'In this study we delve into the rich landscape of widget counting, which may matter for VPS35 assays.'
METHODS = 'Widgets were weighed on a scale with a resolution of 0.1 g, as described before [3].'
RESULTS = 'The “blue” widgets – all 12 of them – held their weight across the week.'
WRITTEN = 'A model wrote this paragraph while reading the page.'
SHORT_CAPTION = 'Figure 1: The bench.'
LONG_CAPTION = 'Figure 2: ' + ' '.join(['The widgets on the bench were weighed and sorted by colour before each run.'] * 5)
REFERENCE = 'Doe J. Counting widgets. Journal of Widgets. 2020.'


def section(name, *pieces):
    return [{'kind': 'heading', 'level': 1, 'text': name, 'section': name},
            *({**piece, 'section': name} for piece in pieces)]


def manuscript(folder):
    """A manuscript with prose to check and every kind of piece the check leaves out."""
    extra = [*section('Introduction', {'kind': 'paragraph', 'text': INTRO}),
             *section('Methods', {'kind': 'paragraph', 'text': METHODS}),
             *section('Results', {'kind': 'paragraph', 'text': RESULTS},
                      {'kind': 'paragraph', 'text': WRITTEN, 'source': 'ai'},
                      {'kind': 'caption', 'text': SHORT_CAPTION}, {'kind': 'caption', 'text': LONG_CAPTION},
                      {'kind': 'table', 'text': 'Group Count Control 12'},
                      {'kind': 'equation', 'text': 'E = mc^2'}),
             *section('References', {'kind': 'paragraph', 'text': REFERENCE})]
    return manuscripts.build(folder, [OPENING], extra=extra, ai_model='claude-test')


def answer(value):
    return io.BytesIO(json.dumps(value).encode('utf-8'))


def windows(text, label_of, score=0.95):
    """One window per passage of an item, at its offsets in the item, labelled by ``label_of``."""
    found, at = [], 0
    for part in text.split(ai.JOINT):
        label = label_of(part)
        found.append({'text': part, 'label': label, 'ai_assistance_score': score if label != ai.HUMAN else 0.03,
                      'confidence': 'High', 'start_index': at, 'end_index': at + len(part),
                      'word_count': len(part.split()), 'token_length': len(part.split()) + 3,
                      'is_humanized': False, 'humanizer_score': 0.05})
        at += len(part) + len(ai.JOINT)
    return found


def result(text, found, returned=None):
    return {'text': text if returned is None else returned, 'version': '4.1', 'headline': 'Mixed',
            'prediction': 'Mixed', 'prediction_short': 'Mixed', 'fraction_ai': 0.5, 'fraction_ai_assisted': 0.0,
            'fraction_human': 0.5, 'windows': found}


def flag(*phrases):
    """Results that read a passage as AI-written when it holds one of the phrases, and human-written otherwise."""
    def label_of(part):
        return 'AI-Generated' if any(phrase in part for phrase in phrases) else ai.HUMAN

    def results(items):
        return [{'index': index, 'id': item['id'], 'task_id': f'task-{index}', 'stage': 'STAGE_SUCCESS', 'error': None,
                 'result': result(item['text'], windows(item['text'], label_of))}
                for index, item in enumerate(items)], []
    return results


class Canned:
    """Pangram's text API from canned bodies. It records every request and never reaches the network.

    ``fail`` maps a path to the HTTP errors it answers first, in order, each as
    (status, body, headers).
    """

    def __init__(self, results=None, models=('default', 'pangram-4'), statuses=('succeeded',), fail=None,
                 refused_items=()):
        self.results = results or flag()
        self.models = list(models)
        self.statuses = list(statuses)
        self.fail = {path: list(errors) for path, errors in (fail or {}).items()}
        self.refused_items = list(refused_items)
        self.requests, self.items = [], None

    def __call__(self, request, timeout=None):
        url = urllib.parse.urlparse(request.full_url)
        body = json.loads(request.data) if request.data else None
        self.requests.append({'method': request.get_method(), 'path': url.path, 'query': url.query,
                              'headers': dict(request.header_items()), 'body': body})
        if self.fail.get(url.path):
            status, said, headers = self.fail[url.path].pop(0)
            raise urllib.error.HTTPError(request.full_url, status, 'error', headers, io.BytesIO(said.encode()))
        if url.path == '/models':
            return answer({'models': self.models})
        if url.path == '/bulk' and request.get_method() == 'POST':
            self.items = body['items']
            accepted = [{'index': index, 'id': item['id'], 'task_id': f'task-{index}'}
                        for index, item in enumerate(self.items) if item['id'] not in self.refused_items]
            failed = [{'index': index, 'id': item['id'], 'task_id': None, 'stage': 'STAGE_FAILED',
                       'error': 'Text could not be read'}
                      for index, item in enumerate(self.items) if item['id'] in self.refused_items]
            return answer({'bulk_id': 'bulk-1', 'status': 'queued', 'total_items': len(self.items),
                           'accepted_items': accepted, 'failed_items': failed})
        if url.path == '/bulk/bulk-1':
            status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
            return answer({'bulk_id': 'bulk-1', 'status': status, 'total_items': len(self.items or [])})
        if url.path == '/bulk/bulk-1/results':
            items, failed = self.results([item for item in self.items if item['id'] not in self.refused_items])
            return answer({'bulk_id': 'bulk-1', 'offset': 0, 'limit': 1000, 'total_items': len(self.items),
                           'items': items, 'failed_items': failed})
        raise AssertionError(f'Unexpected request {request.get_method()} {url.path}')

    def paths(self):
        return [(request['method'], request['path']) for request in self.requests]


def offline(request, timeout=None):
    raise AssertionError('This command must not reach the network')


class Rewriter:
    """A rewriter that answers from a function and keeps every request, in place of claude-code."""

    model = 'fake-model'

    def __init__(self, edit):
        self.edit, self.requests = edit, []

    def __call__(self, request):
        self.requests.append(request)
        return self.edit(request['text'])


def tighten(text):
    return text.replace(' in order to ', ' to ') if ' in order to ' in text else text.replace('studied', 'examined', 1)


class Workspace(unittest.TestCase):
    """A manuscript workspace in a temporary folder, with a command runner that never sends anything."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name) / 'ws'
        self.make()
        self.sleeps = []

    def make(self):
        manuscript(self.root)

    def tearDown(self):
        self.temporary.cleanup()

    def paper(self):
        return verify_workspace(self.root)

    def check(self, *options, opener=offline, environ=None):
        args = build_parser().parse_args(['pangram-check', str(self.root), *options])
        out, err = io.StringIO(), io.StringIO()
        status = ai.check_command('paper-workbench pangram-check', args,
                                  environ={ai.KEY_VARIABLE: KEY} if environ is None else environ,
                                  opener=opener, sleep=self.sleeps.append, out=out, err=err)
        return status, out.getvalue(), err.getvalue()

    def rewrite(self, rewriter, *options):
        args = build_parser().parse_args(['pangram-rewrite', str(self.root), *options])
        out, err = io.StringIO(), io.StringIO()
        status = ai.rewrite_command('paper-workbench pangram-rewrite', args, rewriter=rewriter, out=out, err=err)
        return status, out.getvalue(), err.getvalue()

    def evidence(self, draft='original'):
        folder = self.root if draft == 'original' else self.root / 'revisions' / draft
        return read_json(folder / ai.EVIDENCE)

    def files_hold(self, text):
        return [path for path in self.root.rglob('*') if path.is_file() and text in path.read_text(errors='replace')]


class CostGate(Workspace):
    def test_without_confirm_it_prints_the_cost_and_sends_nothing(self):
        status, out, err = self.check(environ={})
        self.assertEqual(status, 0, err)
        plan = ai.plan_check(self.root)
        self.assertIn(f'{len(plan["passages"])} passages, {plan["words"]} words, {plan["units"]} billable units in '
                      f'{len(plan["items"])} items.', out)
        self.assertIn(f'Estimated cost: ${plan["units"] * ai.PRICE_PER_UNIT:.2f} at $0.04 a unit (an estimate: '
                      'check the price per unit at pangram.com/pricing)', out)
        self.assertIn(ai.LEAVES, out)
        self.assertIn('  Introduction: 1 passages, ', out)
        self.assertIn(ai.MISSING_KEY, out)
        self.assertTrue(out.rstrip().endswith(ai.NOT_SENT))
        self.assertFalse((self.root / ai.EVIDENCE).exists())

    def test_with_a_key_the_gate_does_not_mention_setting_one(self):
        status, out, _ = self.check()
        self.assertEqual(status, 0)
        self.assertNotIn(ai.MISSING_KEY, out)
        self.assertIn(ai.NOT_SENT, out)

    def test_confirm_with_no_key_is_one_plain_line_and_sends_nothing(self):
        status, out, err = self.check('--confirm', environ={ai.KEY_VARIABLE: '  '})
        self.assertEqual(status, 2)
        self.assertEqual(err.strip(), f'paper-workbench pangram-check: {ai.MISSING_KEY}')
        self.assertEqual(out, '')
        self.assertFalse((self.root / ai.EVIDENCE).exists())

    def test_the_command_line_runs_the_gate_with_no_key_and_no_network(self):
        out = io.StringIO()
        environment = {name: value for name, value in os.environ.items() if name != ai.KEY_VARIABLE}
        with patch.dict(os.environ, environment, clear=True), patch.object(ai.urllib.request, 'urlopen', offline), \
                contextlib.redirect_stdout(out):
            self.assertEqual(main(['pangram-check', str(self.root)]), 0)
        self.assertIn(ai.NOT_SENT, out.getvalue())
        help_text = build_parser().format_help()
        self.assertIn('pangram-check', help_text)
        self.assertIn('pangram-rewrite', help_text)


class Prose(Workspace):
    def test_only_paragraphs_and_long_captions_are_prose(self):
        paper = self.paper()
        found = {passage['text']: passage for passage in ai.prose(paper)}
        caption = LONG_CAPTION
        self.assertEqual(set(found), {OPENING, INTRO, METHODS, RESULTS, caption})
        line = manuscripts.line_of(paper, caption)
        self.assertEqual(paper.line_text(line)[found[caption]['start']:], caption)
        self.assertEqual(found[caption]['kind'], 'caption')
        self.assertEqual(found[INTRO]['section'], 'Introduction')
        self.assertEqual(found[OPENING]['section'], '')
        self.assertEqual(found[INTRO]['fingerprint'], ai.fingerprint(INTRO))

    def test_every_kind_of_prose_is_read_whatever_the_converter_called_it(self):
        kinds = {'abstract': 'An abstract the converter named as one.', 'list': 'One item of a list.',
                 'footnote': 'A footnote of the authors.', 'supplement': 'A paragraph of a supplement.',
                 'code': 'for widget in bench: weigh(widget)', 'source': '#figure(image("a.png"))',
                 'figure-description': 'A model described this figure.'}
        pieces = [{'kind': kind, 'text': text, 'section': 'Body'} for kind, text in kinds.items()]
        pieces[-1]['source'] = 'ai'
        base = manuscripts.build(Path(self.temporary.name) / 'kinds', [], extra=pieces, ai_model='claude-test')
        self.assertEqual([(passage['kind'], passage['text']) for passage in ai.prose(base)],
                         [(kind, kinds[kind]) for kind in ('abstract', 'list', 'footnote', 'supplement')])

    def test_a_section_is_named_without_regard_to_case(self):
        plan = ai.plan_check(self.root, sections=['results', 'METHODS'])
        self.assertEqual([passage['text'] for passage in plan['passages']], [METHODS, RESULTS, LONG_CAPTION])
        with self.assertRaisesRegex(ValueError, 'No prose in section Discussion. Sections with prose: '
                                                '\\(none\\), Introduction, Methods, Results.'):
            ai.plan_check(self.root, sections=['Discussion'])

    def test_units_count_each_started_hundred_words_of_an_item(self):
        self.assertEqual([ai.units_of(count) for count in (0, 1, 100, 101, 250)], [1, 1, 1, 2, 3])
        self.assertEqual(ai.billable_words('Retromer’s VPS35-D620N  loss, 12.5 %'), 5)
        plan = ai.plan_check(self.root)
        self.assertEqual(len(plan['items']), 1)
        self.assertEqual(plan['units'], ai.units_of(plan['words']))
        with patch.object(ai, 'ITEM_WORDS', 1):
            plan = ai.plan_check(self.root)
        self.assertEqual(len(plan['items']), 5)
        self.assertEqual(plan['units'], 5)
        with patch.object(ai, 'MAX_UNITS', 4), patch.object(ai, 'ITEM_WORDS', 1):
            with self.assertRaisesRegex(ValueError, 'This check is 5 billable units, over the 4 Pangram takes'):
                ai.plan_check(self.root)


class Check(Workspace):
    def test_a_complete_check_records_each_passage_and_never_the_key(self):
        canned = Canned(flag('delve'))
        status, out, err = self.check('--confirm', opener=canned)
        self.assertEqual(status, 0, err)
        self.assertEqual(canned.paths(), [('GET', '/models'), ('POST', '/bulk'), ('GET', '/bulk/bulk-1'),
                                          ('GET', '/bulk/bulk-1/results')])
        posted = canned.requests[1]
        self.assertEqual(posted['headers']['X-api-key'], KEY)
        self.assertEqual(posted['body']['model'], 'pangram-4')
        self.assertEqual(posted['body']['items'][0]['text'].split(ai.JOINT),
                         [OPENING, INTRO, METHODS, RESULTS, LONG_CAPTION])
        self.assertIn(ai.LEAVES, err)
        check = self.evidence()['checks'][0]
        self.assertEqual((check['id'], check['state'], check['model'], check['version'], check['bulk_id']),
                         ('check-1', 'complete', 'pangram-4', '4.1', 'bulk-1'))
        self.assertTrue(re.fullmatch(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00', check['date']))
        intro = next(passage for passage in check['passages'] if passage['text'] == INTRO)
        self.assertEqual({key: intro[key] for key in ('line', 'label', 'score', 'confidence', 'humanized',
                                                      'flagged', 'coverage', 'words', 'section', 'state')},
                         {'line': manuscripts.line_of(self.paper(), INTRO), 'label': 'AI-Generated', 'score': 0.95,
                          'confidence': 'High', 'humanized': False, 'flagged': True, 'coverage': 1.0,
                          'words': len(INTRO.split()), 'section': 'Introduction', 'state': 'checked'})
        self.assertEqual(sum(passage['flagged'] for passage in check['passages']), 1)
        self.assertIn(f'{ai.READS_AS}:\n  paper.md line {intro["line"]} (Introduction): AI-Generated, High '
                      'confidence, score 0.95, 100 percent of the passage', out)
        self.assertIn('5 of 5 passages checked. 1 flagged.', out)
        self.assertEqual(self.files_hold(KEY), [])

    def test_changed_leaves_out_passages_with_a_stored_result(self):
        self.assertEqual(self.check('--confirm', '--section', 'Introduction', opener=Canned())[0], 0)
        plan = ai.plan_check(self.root, changed=True)
        self.assertEqual(plan['already'], 1)
        self.assertNotIn(INTRO, [passage['text'] for passage in plan['passages']])
        status, out, _ = self.check('--changed')
        self.assertIn('1 passages already have a stored result and are left out.', out)
        self.assertEqual(self.check('--confirm', '--changed', opener=Canned())[0], 0)
        status, _, err = self.check('--changed')
        self.assertEqual(status, 2)
        self.assertIn('Nothing to check: every passage in scope already has a stored result.', err)

    def test_a_refused_key_at_the_model_list_sends_no_text_and_records_nothing(self):
        canned = Canned(fail={'/models': [(401, json.dumps({'detail': f'Invalid key {KEY}'}), {})]})
        status, out, err = self.check('--confirm', opener=canned)
        self.assertEqual(status, 2)
        self.assertIn('nothing was sent: Pangram refused the key (401). Check PANGRAM_API_KEY. It said: '
                      '{"detail": "Invalid key [key]"}.', err)
        self.assertNotIn(KEY, err)
        self.assertEqual(canned.paths(), [('GET', '/models')])
        self.assertFalse((self.root / ai.EVIDENCE).exists())

    def test_an_unknown_model_is_refused_before_any_text_is_sent(self):
        canned = Canned(models=('default',))
        status, _, err = self.check('--confirm', opener=canned)
        self.assertEqual(status, 2)
        self.assertIn('Pangram does not list model pangram-4 for this key. It lists: default.', err)
        self.assertEqual(canned.paths(), [('GET', '/models')])

    def test_no_credit_is_recorded_as_refused_and_never_as_a_clean_result(self):
        canned = Canned(fail={'/bulk': [(402, '{"detail": "Insufficient credits"}', {})]})
        status, out, err = self.check('--confirm', opener=canned)
        self.assertEqual(status, 2)
        check = self.evidence()['checks'][0]
        self.assertEqual((check['state'], check['http_status'], check['bulk_id']), ('refused', 402, None))
        self.assertTrue(check['error'].startswith('Pangram answered 402: the account is out of credit. It said:'))
        self.assertEqual({passage['state'] for passage in check['passages']}, {'not_checked'})
        self.assertIn('check-1 of draft original, Pangram model pangram-4: refused.', out)
        self.assertIn('No passage has a result. 5 passages are not checked.', out)
        view = ai.detector_view(self.root, 'original')
        self.assertEqual((view['flagged'], view['human'], len(view['not_checked'])), ([], 0, 5))
        self.assertEqual(view['checks'][0]['state'], 'refused')

    def test_too_many_units_is_recorded_as_refused(self):
        canned = Canned(fail={'/bulk': [(413, '', {})]})
        self.assertEqual(self.check('--confirm', opener=canned)[0], 2)
        check = self.evidence()['checks'][0]
        self.assertEqual(check['error'], 'Pangram answered 413: the request is over its 1,000 billable units.')

    def test_an_unreachable_service_is_a_plain_line(self):
        def unreachable(request, timeout=None):
            raise urllib.error.URLError('Name or service not known')
        status, _, err = self.check('--confirm', opener=unreachable)
        self.assertEqual(status, 2)
        self.assertIn('nothing was sent: Pangram could not be reached: Name or service not known.', err)

    def test_too_many_requests_waits_as_asked_and_asks_again(self):
        canned = Canned(fail={'/bulk/bulk-1': [(429, '', {'Retry-After': '2'}), (429, '', {})]})
        self.assertEqual(self.check('--confirm', opener=canned)[0], 0)
        self.assertEqual(self.sleeps, [2.0, 5.0])
        self.assertEqual(self.evidence()['checks'][0]['state'], 'complete')

    def test_a_partial_job_names_the_passages_it_did_not_check(self):
        def results(items):
            done, failed = flag('delve')(items[:2])
            failed = [{'index': index, 'id': item['id'], 'task_id': f'task-{index}', 'stage': 'STAGE_FAILED',
                       'error': 'Internal error'} for index, item in enumerate(items) if index >= 2]
            return done, failed
        with patch.object(ai, 'ITEM_WORDS', 1):
            status, out, _ = self.check('--confirm', opener=Canned(results, statuses=('partial',)))
        self.assertEqual(status, 1)
        check = self.evidence()['checks'][0]
        self.assertEqual(check['state'], 'partial')
        self.assertEqual([passage['state'] for passage in check['passages']], ['checked'] * 2 + ['not_checked'] * 3)
        self.assertEqual([item['state'] for item in check['items']], ['checked'] * 2 + ['not_checked'] * 3)
        self.assertIn('2 of 5 passages checked. 1 flagged.', out)
        self.assertIn('Not checked, so this is not a clean result for them:', out)
        self.assertIn(f'paper.md line {manuscripts.line_of(self.paper(), METHODS)} (Methods): Not checked: '
                      'Internal error', out)

    def test_an_item_refused_at_submission_is_not_checked(self):
        with patch.object(ai, 'ITEM_WORDS', 1):
            plan = ai.plan_check(self.root)
            canned = Canned(refused_items=[f'original-check-1-{len(plan["items"])}'], statuses=('partial',))
            status, _, _ = self.check('--confirm', opener=canned)
        self.assertEqual(status, 1)
        last = self.evidence()['checks'][0]['passages'][-1]
        self.assertEqual((last['text'], last['state'], last['error']),
                         (LONG_CAPTION, 'not_checked', 'Not checked: Text could not be read'))

    def test_a_failed_job_checks_nothing(self):
        def results(items):
            return [], [{'index': index, 'id': item['id'], 'task_id': None, 'stage': 'STAGE_FAILED', 'error': None}
                        for index, item in enumerate(items)]
        status, out, _ = self.check('--confirm', opener=Canned(results, statuses=('failed',)))
        self.assertEqual(status, 2)
        check = self.evidence()['checks'][0]
        self.assertEqual(check['state'], 'failed')
        self.assertIn('Not checked: No result: the item ended at stage STAGE_FAILED.', out)

    def test_a_job_still_running_stays_pending_and_is_read_later_at_no_cost(self):
        canned = Canned(flag('delve'), statuses=('queued', 'running'))
        status, out, _ = self.check('--confirm', '--wait', '10', opener=canned)
        self.assertEqual(status, 1)
        check = self.evidence()['checks'][0]
        self.assertEqual((check['state'], check['bulk_id'], check['bulk_status']), ('pending', 'bulk-1', 'running'))
        self.assertIn('Read it later with --fetch check-1, within 48 hours.', out)
        self.assertEqual(ai.detector_view(self.root, 'original')['checks'][0]['state'], 'pending')
        canned.statuses = ['succeeded']
        status, out, _ = self.check('--fetch', 'check-1', opener=canned)
        self.assertEqual(status, 0)
        self.assertEqual([path for path in canned.paths() if path[0] == 'POST'], [('POST', '/bulk')])
        check = self.evidence()['checks'][0]
        self.assertEqual((check['state'], check['error']), ('complete', None))
        self.assertEqual(len(self.evidence()['checks']), 1)
        self.assertEqual(self.check('--fetch', 'check-1', opener=canned)[0], 2)

    def test_results_pangram_no_longer_keeps_fail_the_check(self):
        canned = Canned(statuses=('running',))
        self.check('--confirm', '--wait', '5', opener=canned)
        canned.fail['/bulk/bulk-1'] = [(404, '', {})]
        status, out, _ = self.check('--fetch', 'check-1', opener=canned)
        self.assertEqual(status, 2)
        self.assertIn('It keeps bulk results 48 hours', out)
        self.assertEqual(self.evidence()['checks'][0]['state'], 'failed')


class Placement(unittest.TestCase):
    """Windows land on the passages they cover, in offsets of the manuscript line each passage is on."""

    PASSAGES = [{'document': 'paper.md', 'line': 3, 'section': 'A', 'kind': 'paragraph', 'start': 0,
                 'text': 'The “blue” widgets – all 12 – held.', 'words': 6},
                {'document': 'paper.md', 'line': 9, 'section': 'B', 'kind': 'caption', 'start': 9,
                 'text': 'A second passage about  the bench.', 'words': 6}]

    def window(self, text, start, end, label='AI-Generated'):
        return {'text': text, 'label': label, 'ai_assistance_score': 0.9, 'confidence': 'Medium',
                'start_index': start, 'end_index': end, 'word_count': 3, 'is_humanized': True,
                'humanizer_score': 0.7}

    def test_a_window_across_two_passages_is_on_both(self):
        sent = ai.item_text(self.PASSAGES)
        read, lost = ai.read_item(self.PASSAGES, result(sent, [self.window(sent, 0, len(sent))]))
        self.assertEqual(lost, [])
        self.assertEqual([passage['label'] for passage in read], ['AI-Generated'] * 2)
        self.assertEqual(read[1]['windows'][0]['start'], 9)
        self.assertEqual(read[1]['windows'][0]['end'], 9 + len(self.PASSAGES[1]['text']))
        self.assertEqual((read[0]['humanized'], read[0]['humanizer_score']), (True, 0.7))

    def test_normalised_text_is_matched_by_the_window_text(self):
        sent = ai.item_text(self.PASSAGES)
        returned = sent.replace('“', '"').replace('”', '"').replace('–', '-').replace('  ', ' ')
        second = 'A second passage about the bench.'
        found = [self.window(returned[:returned.index('held.') + 5], 0, 99, label=ai.HUMAN),
                 self.window(second, returned.index(second), len(returned))]
        read, lost = ai.read_item(self.PASSAGES, result(sent, found, returned=returned))
        self.assertEqual(lost, [])
        self.assertEqual([(passage['label'], passage['flagged']) for passage in read],
                         [(ai.HUMAN, False), ('AI-Generated', True)])
        self.assertEqual(read[1]['coverage'], 1.0)
        self.assertEqual((read[1]['windows'][0]['start'], read[1]['windows'][0]['end']),
                         (9, 9 + len(self.PASSAGES[1]['text'])))

    def test_a_window_that_is_not_in_the_text_sent_is_kept_apart(self):
        sent = ai.item_text(self.PASSAGES)
        found = [self.window('Nothing like this was ever sent.', 0, 10),
                 self.window(self.PASSAGES[0]['text'], 0, len(self.PASSAGES[0]['text']))]
        read, lost = ai.read_item(self.PASSAGES, result(sent, found, returned=sent + ' '))
        self.assertEqual(lost, [{'label': 'AI-Generated', 'score': 0.9, 'excerpt': 'Nothing like this was ever sent.'}])
        self.assertEqual([passage['state'] for passage in read], ['checked', 'not_covered'])
        record = {'items': [{'id': 'x'}], 'passages': read, 'unplaced': lost}
        self.assertEqual(ai.check_state(record), 'partial')

    def test_an_unknown_label_never_reads_as_human_written(self):
        sent = self.PASSAGES[0]['text']
        read, _ = ai.read_item(self.PASSAGES[:1], result(sent, [self.window(sent, 0, len(sent), label='Mixed')]))
        self.assertEqual((read[0]['label'], read[0]['flagged']), ('Mixed', True))
        self.assertEqual([ai.rank(label) for label in ('AI-Generated', 'AI-Assisted', 'Mixed', ai.HUMAN)],
                         [0, 1, 2, 3])


class Rewrite(Workspace):
    """The rewrite loop on a Paper Scaffold draft, whose paragraphs are editable source spans."""

    def make(self):
        import_scaffold(FIXTURE, self.root)
        verify_workspace(self.root)

    def passage(self, start):
        return next(passage for passage in ai.prose(self.paper()) if passage['text'].startswith(start))

    def test_a_flagged_passage_is_rewritten_as_a_proposal_and_its_recheck_is_priced(self):
        self.assertEqual(self.check('--confirm', opener=Canned(flag('We studied')))[0], 0)
        rewriter = Rewriter(tighten)
        status, out, err = self.rewrite(rewriter)
        self.assertEqual(status, 0, err)
        flagged = self.passage('We studied')
        self.assertEqual([request['text'] for request in rewriter.requests], [flagged['text']])
        samples = rewriter.requests[0]['samples']
        self.assertTrue(samples)
        self.assertNotIn(flagged['text'], samples)
        review = read_json(self.root / 'reviews' / 'ai-rewrite-1.json')
        finding = review['findings'][0]
        self.assertEqual((finding['placement'], finding['category'], finding['kind'], finding['line']),
                         ('anchored', 'copyedit', 'edit', flagged['line']))
        self.assertEqual(finding['replacement'], tighten(flagged['text']))
        self.assertIn('A detector reads this as AI-written: AI-Generated', finding['comment'])
        self.assertIn('not a finding about who wrote it', ' '.join(review['limitations']))
        record = self.evidence()['rewrites'][0]
        self.assertEqual((record['status'], record['round'], record['finding'], record['to']),
                         ('proposed', 1, 'ai-rewrite-1-1', ai.fingerprint(tighten(flagged['text']))))
        self.assertIn('Saved 1 proposed rewrites as review ai-rewrite-1 of draft original.', out)
        self.assertIn('To re-check only the rewritten passages:', out)
        self.assertIn(ai.LEAVES, out)
        self.assertIn(f'pangram-check {self.root} --draft original --proposals ai-rewrite-1 --confirm', out)
        plan = ai.plan_check(self.root, proposals='ai-rewrite-1')
        self.assertEqual([passage['text'] for passage in plan['passages']], [tighten(flagged['text'])])

    def test_a_rewrite_that_changes_a_number_or_a_qualifier_is_held(self):
        self.check('--confirm', opener=Canned(flag('We studied')))
        rewriter = Rewriter(lambda text: text.replace('12', 'twelve').replace('may', 'will'))
        status, out, _ = self.rewrite(rewriter)
        self.assertEqual(status, 1)
        self.assertEqual(len(rewriter.requests), 2)
        self.assertEqual(rewriter.requests[0]['refused'], [])
        self.assertIn('Numerical values or their order changed', rewriter.requests[1]['refused'])
        self.assertIn('Held paper.md line 5 (Introduction): Numerical values or their order changed. A '
                      'qualification, negation, or inference term changed.', out)
        self.assertFalse((self.root / 'reviews' / 'ai-rewrite-1.json').exists())
        self.assertEqual(self.evidence()['rewrites'][0]['status'], 'held')

    def test_the_guards_hold_dropped_terms_and_citations_and_unchanged_text(self):
        passage = {'text': 'Loss of VPS35 in HeLa cells may cut uptake [3].', 'start': 0}
        line = passage['text']
        self.assertEqual(ai.rewrite_reasons(passage, None, line, 'Loss of the protein in HeLa cells may cut uptake [3].'),
                         ['Technical terms dropped: VPS35'])
        self.assertIn('Citation markers or their order changed',
                      ai.rewrite_reasons(passage, None, line, 'Loss of VPS35 in HeLa cells may cut uptake.'))
        self.assertEqual(ai.rewrite_reasons(passage, None, line, 'Loss of VPS35 in HeLa cells may cut uptake [4].'),
                         ['Numerical values or their order changed', 'Citation markers or their order changed'])
        self.assertEqual(ai.rewrite_reasons(passage, None, line, passage['text']),
                         ['The rewrite is the passage unchanged'])
        self.assertEqual(ai.rewrite_reasons(passage, None, line, 'VPS35 HeLa may [3].'),
                         ['The rewrite is much shorter or longer than the passage, so it may drop or add a claim'])
        self.assertEqual(ai.terms('VPS35’s role in HeLa cells, p < 0.05, at 37 °C and 5% CO2 with µM doses'),
                         {'VPS35', 'HeLa', 'CO2', '°C', 'µM'})

    def test_a_rewrite_waits_for_its_recheck_and_stops_at_the_round_limit(self):
        self.check('--confirm', opener=Canned(flag('root bending in 12')))
        rewriter = Rewriter(tighten)
        self.assertEqual(self.rewrite(rewriter, '--max-rounds', '2')[0], 0)
        status, out, _ = self.rewrite(rewriter, '--max-rounds', '2')
        self.assertIn('the rewrite in ai-rewrite-1 has not been re-checked yet, so it is not rewritten again.', out)
        self.assertEqual(len(rewriter.requests), 1)
        self.assertEqual(self.check('--confirm', '--proposals', 'ai-rewrite-1',
                                    opener=Canned(flag('root bending in 12')))[0], 0)
        status, out, _ = self.rewrite(rewriter, '--max-rounds', '2')
        self.assertEqual(status, 0)
        second = read_json(self.root / 'reviews' / 'ai-rewrite-2.json')['findings'][0]
        first = tighten(self.passage('We studied')['text'])
        self.assertEqual(rewriter.requests[-1]['text'], first)
        self.assertEqual(second['replacement'], tighten(first))
        self.assertEqual(second['quote'], self.passage('We studied')['text'])
        self.assertIn('It replaces the rewrite in review ai-rewrite-1', second['comment'])
        self.check('--confirm', '--proposals', 'ai-rewrite-2', opener=Canned(flag('root bending in 12')))
        status, out, _ = self.rewrite(rewriter, '--max-rounds', '2')
        self.assertEqual(len(rewriter.requests), 2)
        self.assertIn('paper.md line 5 (Introduction) still reads as AI-written to the detector after 2 rewrites, '
                      'the limit of 2. It is left for the author.', out)
        view = ai.detector_view(self.root, 'original')
        self.assertEqual([(item['line'], item['rounds']) for item in view['flagged']], [(5, 2)])
        self.assertEqual([(item['review_id'], item['flagged']) for item in view['proposals']],
                         [('ai-rewrite-1', True), ('ai-rewrite-2', True)])

    def test_a_rewrite_that_now_reads_as_human_written_goes_to_the_author(self):
        self.check('--confirm', opener=Canned(flag('We studied')))
        rewriter = Rewriter(tighten)
        self.rewrite(rewriter)
        self.check('--confirm', '--proposals', 'ai-rewrite-1', opener=Canned(flag('nothing matches this')))
        status, out, _ = self.rewrite(rewriter)
        self.assertEqual(status, 0)
        self.assertEqual(len(rewriter.requests), 1)
        self.assertIn('the rewrite in ai-rewrite-1 no longer reads as AI-written to the detector. Accept or reject '
                      'it in the viewer.', out)

    def test_a_rejected_rewrite_is_not_rechecked_and_the_passage_is_rewritten_again(self):
        self.check('--confirm', opener=Canned(flag('We studied')))
        rewriter = Rewriter(tighten)
        self.rewrite(rewriter)
        write_json(self.root / 'decisions' / 'ai-rewrite-1.json',
                   {'paper_id': self.paper().paper_id, 'review_id': 'ai-rewrite-1', 'revision': 1,
                    'items': {'ai-rewrite-1-1': 'rejected'}, 'annotations': {}})
        status, _, err = self.check('--proposals', 'ai-rewrite-1')
        self.assertEqual(status, 2)
        self.assertIn('Review ai-rewrite-1 proposes no rewrite the author has not rejected.', err)
        self.assertEqual(self.rewrite(rewriter)[0], 0)
        self.assertEqual(rewriter.requests[-1]['text'], self.passage('We studied')['text'])
        self.assertEqual(self.evidence()['rewrites'][-1]['round'], 2)

    def test_nothing_flagged_means_nothing_rewritten(self):
        status, _, err = self.rewrite(Rewriter(tighten))
        self.assertEqual(status, 2)
        self.assertIn('have no Pangram check. Run pangram-check first.', err)
        self.check('--confirm', opener=Canned())
        status, out, _ = self.rewrite(Rewriter(tighten))
        self.assertEqual(status, 0)
        self.assertIn('No passage in scope is flagged, so nothing was rewritten.', out)


class Claude(unittest.TestCase):
    """The claude-code rewriter, with the binary and the process faked, so no model runs."""

    def test_the_brief_never_mentions_the_detector(self):
        prompt = ai.rewrite_prompt({'text': 'The passage.', 'section': 'Methods', 'samples': ['One sample.'],
                                    'refused': ['Numerical values or their order changed']})
        for word in ('detector', 'pangram', 'flag', 'artificial', 'human-written'):
            self.assertNotIn(word, prompt.lower())
        self.assertIsNone(re.search(r'\bAI\b', prompt, re.I))
        for text in ("author's own voice", 'Sample 1:\nOne sample.', 'from the section Methods:\n\nThe passage.',
                     'Your last rewrite was refused because: Numerical values or their order changed.'):
            self.assertIn(text, prompt)

    def test_claude_runs_with_no_tools_no_settings_and_no_keys(self):
        calls = []

        def run(command, **options):
            calls.append((command, options))
            return SimpleNamespace(stdout=json.dumps({'type': 'result', 'is_error': False,
                                                      'structured_output': {'rewrite': 'New text.'}}),
                                   stderr='', returncode=0)
        secrets = {ai.KEY_VARIABLE: KEY, 'ANTHROPIC_API_KEY': 'sk-test', 'ANTHROPIC_AUTH_TOKEN': 'token'}
        with patch.dict(os.environ, secrets), patch.object(ai.shutil, 'which', return_value='/opt/claude'), \
                patch.object(ai.subprocess, 'run', run):
            rewriter = ai.claude_rewriter(model='claude-test')
            self.assertEqual(rewriter({'text': 'Old text.', 'section': '', 'samples': [], 'refused': []}),
                             'New text.')
        command, options = calls[0]
        self.assertEqual(command[0], '/opt/claude')
        for flag_, value in (('--tools', ''), ('--setting-sources', ''), ('--model', 'claude-test'),
                             ('--permission-prompts', 'none'), ('--output-format', 'json')):
            self.assertEqual(command[command.index(flag_) + 1], value)
        self.assertIn('--no-session-persistence', command)
        self.assertFalse(set(secrets) & set(options['env']))
        self.assertNotIn(KEY, json.dumps(command))
        self.assertEqual(options['env']['CI'], '1')
        self.assertFalse(Path(options['cwd']).exists())
        self.assertNotEqual(Path(options['cwd']).resolve(), Path.cwd().resolve())

    def test_claude_answers_that_are_not_a_rewrite_are_refused(self):
        answers = [SimpleNamespace(stdout='not json', stderr='boom', returncode=1),
                   SimpleNamespace(stdout=json.dumps({'is_error': True, 'result': 'Rate limited'}), stderr='',
                                   returncode=1),
                   SimpleNamespace(stdout=json.dumps({'result': '{"other": 1}'}), stderr='', returncode=0)]
        with patch.object(ai.shutil, 'which', return_value='/opt/claude'), \
                patch.object(ai.subprocess, 'run', side_effect=answers):
            rewriter = ai.claude_rewriter()
            for message in ('did not answer with JSON: boom', 'ended with an error: Rate limited',
                            'answered with no rewrite'):
                with self.assertRaisesRegex(ValueError, message):
                    rewriter({'text': 'x', 'section': '', 'samples': [], 'refused': []})
        with patch.object(ai.shutil, 'which', return_value=None):
            with self.assertRaisesRegex(ValueError, 'claude is not installed or not on this PATH'):
                ai.claude_rewriter()


class Viewer(Workspace):
    def test_the_viewer_serves_the_flagged_passages_of_the_draft(self):
        self.check('--confirm', opener=Canned(flag('delve')))
        server = make_server(self.root, 0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            connection = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=10)
            connection.request('GET', '/api/detector', headers={'Host': f'127.0.0.1:{server.server_port}'})
            response = connection.getresponse()
            status, view = response.status, json.loads(response.read())
            connection.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
        self.assertEqual(status, 200)
        self.assertEqual(view['wording'], 'A detector reads this as AI-written')
        self.assertEqual([(item['line'], item['label'], item['check'], item['version']) for item in view['flagged']],
                         [(manuscripts.line_of(self.paper(), INTRO), 'AI-Generated', 'check-1', '4.1')])
        self.assertEqual((view['human'], view['not_checked']), (4, []))
        self.assertNotIn(KEY, json.dumps(view))

    def test_a_workspace_with_no_check_shows_no_panel(self):
        view = ai.detector_view(self.root, 'original')
        self.assertEqual((view['checks'], view['flagged'], view['proposals']), ([], [], []))


if __name__ == '__main__':
    unittest.main()
