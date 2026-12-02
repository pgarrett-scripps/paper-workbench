# AI-writing check and rewrite loop

`paper-workbench pangram-check` asks Pangram how the prose of a draft reads, and records the answer as evidence in the workspace. `paper-workbench pangram-rewrite` has claude-code rewrite only the passages Pangram flagged, as proposed edits the author accepts or rejects. A detector's reading says how a passage reads to that detector. It is never a finding about who wrote the passage, and the app words it that way everywhere: "A detector reads this as AI-written".

The code is `paper_workspace/ai_detection.py`, and `tests/test_ai_detection.py` covers it against canned Pangram answers and a stand-in rewriter. No test sends text or runs a model.

## Check a draft

```bash
paper-workbench pangram-check my-workspace
paper-workbench pangram-check my-workspace --confirm
```

1. **Without `--confirm` nothing is sent.** The command prints the passages and words of each section, the billable units and an estimated cost in total, says the text would leave the machine, and stops. It makes no network call and needs no key.
2. **With `--confirm` the text goes to Pangram.** The command first lists the models the key may use, so a refused key or an unknown model stops it before any text is sent. It then posts the passages to Pangram's bulk API, waits up to `--wait` seconds, 600 by default, and reads the results.
3. **The result is evidence.** It is stored in `ai-detection.json` beside the draft, in the workspace folder for `original` and in `revisions/DRAFT` for a later draft. Each passage keeps its document, line and offset, section, kind, text, word count, label, top score, confidence, humanizer flag and score, the share of it that flagged windows cover, and each window on it. The check keeps the Pangram model, the model version Pangram reported, the date, the bulk job id and the cost estimate.
4. **Scope.** `--draft` picks a draft and `--document` a supplement. `--section NAME`, repeatable, checks only those sections, matched with no regard to case. `--changed` leaves out every passage whose exact text already has a stored result on this draft or a draft before it.
5. **Never automatic.** No other command calls Pangram, and nothing runs it in the background.

The check sends prose only: paragraphs, the abstract, list items, footnotes and supplement paragraphs, whatever kind name the converter gave them, and figure and table captions of 50 words or more. It leaves out the title, headings, equations, tables, the reference section, code, Typst source kept verbatim and every piece a model wrote while reading the PDF. Passages are joined with blank lines into as few items as fit under 3,000 words each.

### Cost

Pangram bills each item by the hundred words, rounded up, so the app packs passages into as few items as it can. The estimate uses $0.04 a unit, and every cost line says it is an estimate to check against pangram.com/pricing. A check over the 1,000 units Pangram takes in one request is refused before anything is sent, with a note to check fewer sections at a time.

### The key

The key comes from `PANGRAM_API_KEY` and nowhere else. It goes in the request header and is never written to the workspace, the evidence, a log or a child process. When it is missing, the command prints one line saying how to set it. An error body Pangram sends back is scrubbed of the key before it is shown or stored.

### What a check can end as

| State | Meaning | Exit code |
| --- | --- | --- |
| `complete` | Every passage has a reading and every window was placed | 0 |
| `partial` | Some passages have a reading and the rest are listed as not checked | 1 |
| `pending` | The job was still running when the wait ended. Read it later, at no cost, with `--fetch CHECK_ID` within 48 hours | 1 |
| `failed` | No passage has a reading, or Pangram no longer keeps the results | 2 |
| `refused` | Pangram refused the request, for a bad key (401), no credit (402) or too many units (413). The passages are recorded as not checked | 2 |

A refused key or an unknown model at the model list records nothing, because no text was sent. A 429 is retried after the wait Pangram asks for, between 1 and 60 seconds, up to three times. An item Pangram fails, a passage no window fell on and a window that could not be placed in the text sent are each recorded and reported. None of them reads as a clean result.

A window that crosses from one passage into the next counts for both, because Pangram reads the item as one text. When Pangram returns the text exactly as sent, windows are placed by their offsets. When it returns a normalised copy, each window is found in the sent text by its own text, with quotes, dashes and spaces folded. A window found in neither way is kept apart as unplaced, and the check is `partial`.

## Rewrite the flagged passages

```bash
paper-workbench pangram-rewrite my-workspace
paper-workbench pangram-check my-workspace --proposals ai-rewrite-1 --confirm
```

1. **Only flagged passages.** The command reads the stored checks of the draft and the drafts before it and takes only the passages whose latest reading is flagged.
2. **claude-code rewrites each one.** The brief asks for plain, specific writing in the author's own voice, with up to three other passages of the manuscript as samples, the ones the detector read as human-written first. The brief never mentions a detector. claude runs with no tools, no settings, no session saved, in an empty temporary folder, and with an environment that holds neither `PANGRAM_API_KEY` nor any Anthropic key. `--model` sets its model.
3. **The copy-edit guards apply.** A rewrite is held when it changes a number or the order of numbers, a qualifier or inference term, markup, a line break or a citation marker, which are the guards a copy edit already passes. It is also held when it drops or adds a technical term, leaves the passage unchanged, or is under half or over one and a half times the passage's length. A held rewrite is tried once more with the reasons, then reported. On a Paper Scaffold draft a passage with no editable source span is held too.
4. **Proposals, not edits.** Rewrites that pass are saved as copyedit cards in review `ai-rewrite-N` of the draft. The author accepts or rejects each in `serve`, and the viewer's revision button applies the accepted ones, as for any copy edit. Each card quotes the detector's reading and says to accept it only if it says what the passage says.
5. **Re-check only the rewrites.** The command prints the cost of checking only the proposed text and the `pangram-check --proposals REVIEW_ID --confirm` command that does it. A rejected proposal is left out.

Each passage gets at most `--max-rounds` rewrites, 3 by default and 5 at most, and a held attempt counts as one. A passage whose proposal has not been re-checked is not rewritten again. A proposal the detector no longer flags goes to the author. A passage still flagged at the limit is reported as left for the author and is not rewritten again. A further round of a passage starts from its latest proposal and replaces it, and its card names the review whose proposal it replaces so the author can reject that one.

## The viewer

`serve` shows an "AI-writing detector" panel beside the issue ledger when the draft or a draft before it has a check. It lists each flagged passage with its reading, a link to its line, the Pangram model and version, the check and its date, and how many times it has been rewritten. It then lists every check that is not complete, with why, every passage that was not checked, and each proposed rewrite with its re-check. The panel opens by itself when anything is flagged. The data comes from `/api/detector`.

## Not settled without a live call

These were built from Pangram's public documentation and tested only against canned answers.

1. **Price and word count.** The $0.04 unit price, and how Pangram counts the words of an item against the 100-word unit.
2. **Returned text and offsets.** Whether the `text` of a result is the text as sent, and whether window offsets count characters of that text. The app falls back to finding each window's text when the two differ.
3. **Window edges.** Whether windows break at paragraph boundaries, which decides how often a window covers two passages.
4. **Job stages and error bodies.** The names of the in-progress stages, the shape of error bodies, any limit on the length of one item or of an item id, and whether a 5xx on the bulk POST may still have created a job.
5. **Retention.** That results are kept 48 hours, which `--fetch` relies on.
