# Private URL Ballot Button + Averaged Speaks Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** On private URL record pages, show the ballot link as an obvious button in the second column, and show weighted-to-three speaker scores averaged (60 → 20).

**Architecture:** Python-only changes in the table builders. Column order is the order of `add_*_column` calls; the cell `text` is rendered as HTML by `CellContent.vue`, so a Bootstrap button span needs no Vue change.

**Tech Stack:** Django, Tabbycat table builders, Bootstrap 4 classes.

**Spec:** `docs/superpowers/specs/2026-12-11-privateurl-ballot-link-design.md`

## Global Constraints

- Only private URL pages change; admin and public record pages keep the ballot column last and as a plain link.
- Reuse the existing translated string `_("View Ballot")`; no new msgids.
- Button markup: `<span class="btn btn-primary btn-sm">…</span>`, cell class `no-wrap`.
- Weighted scores divide by the same ballot's `TeamScore.votes_possible`; when missing or 0, divide by 1 (same as `standings/speakers.py:150`).
- Commits carry only the user's identity, no AI trailers.
- Tests run in Docker with the working tree mounted (no rebuild): override file with `services: {web: {volumes: ["/Users/sebastiangrof/Documents/SDA/tabbycat:/tcd"]}}`, then `docker compose -f docker-compose.yml -f <ov.yml> run --rm web python ./tabbycat/manage.py test participants.tests.test_redaction`.

## Review Focus

- Default weighting (`tabbycat-default`): scores unchanged and `votes_possible` never read. Covered by the existing `test_score_tooltips` (Task 1 adds the pref to its fixture).
- `votes_possible` is `None` (imported/old ballots): show the raw score. Test in Task 1.
- Non-integer results (61/3): formatted through `metricformat`, same as elsewhere. Test in Task 1.
- "No ballot" / "No scores" / bye cells stay plain text, not buttons. Test in Task 2.
- Adjudicator private URL (not only team): button in the second column too. Manual check in Task 3.

---

### Task 1: Averaged speaker scores under weighted-to-three

**Files:**
- Modify: `tabbycat/participants/tables.py:37-48` (`TeamResultTableBuilder.add_speaker_scores_column`)
- Test: `tabbycat/participants/tests/test_redaction.py`

**Interfaces:**
- Consumes: `teamscores` items with `.votes_possible` and `.debate_team.speaker_scores[*].score`.
- Produces: unchanged signature `add_speaker_scores_column(self, teamscores)`.

- [ ] **Step 1: Write failing tests** in `RecordRedactionTests`: add `'adjudicator_weighting': 'tabbycat-default'` to `self.preferences` in `setUp`. Add `test_weighted_to_three_scores_are_averaged`: pref `weighted-to-three`, admin=True, `has_permission` patched True, teamscore `SimpleNamespace(votes_possible=3, debate_team=SimpleNamespace(speaker_scores=[score 60, score 61]))` → `text == metricformat(20.0) + ', ' + metricformat(61 / 3)` and tooltip starts with `metricformat(20.0) + ' for '`. Add `test_weighted_to_three_without_votes_possible`: `votes_possible=None`, score 60 → `text == metricformat(60.0)`.
- [ ] **Step 2: Run** the Docker test command; the two new tests FAIL (raw 60/61 shown).
- [ ] **Step 3: Implement**: `weighted = self.tournament.pref('adjudicator_weighting') == 'weighted-to-three'`; per teamscore `divisor = (ts.votes_possible or 1) if weighted else 1`; use `metricformat(ss.score / divisor)` in text and tooltip. Read `votes_possible` only when weighted.
- [ ] **Step 4: Run** the tests; PASS.
- [ ] **Step 5: Commit** `Average weighted-to-three speaker scores on record pages`.

### Task 2: Ballot link rendered as a button on private URLs

**Files:**
- Modify: `tabbycat/utils/tables.py:971-986` (`add_speaker_debate_ballot_link_column`) and the `elif self.private_url:` branch at `:1000-1027` (`add_debate_ballot_link_column`)
- Test: `tabbycat/participants/tests/test_redaction.py`

**Interfaces:**
- Produces: unchanged signatures; link cells become `{'text': '<span class="btn btn-primary btn-sm">' + _("View Ballot") + '</span>', 'link': ..., 'class': 'no-wrap'}`.

- [ ] **Step 1: Write failing test** `test_private_ballot_link_is_button`: `TeamResultTableBuilder(tournament=self.tournament, admin=False, private_url=True)`, set `table.private_url_key = 'abc'`; debates `[SimpleNamespace(confirmed_ballot=None, round=None), SimpleNamespace(confirmed_ballot=SimpleNamespace(result=SimpleNamespace(uses_speakers=True)), round=None)]`; patch `utils.tables.reverse_round` to return `'/x/'`; call `add_speaker_debate_ballot_link_column`. Assert row 0 cell is the plain `'No ballot'` string; row 1 cell has `'btn btn-primary btn-sm'` in text, `link == '/x/'`, `class == 'no-wrap'`.
- [ ] **Step 2: Run**; FAIL.
- [ ] **Step 3: Implement** a module-level `_ballot_button(text: str) -> str` in `utils/tables.py` returning the span, used in both private-URL link cells (not for the bye cell, which has no link). Add `'class': 'no-wrap'` to those cells.
- [ ] **Step 4: Run**; PASS.
- [ ] **Step 5: Commit** `Show private URL ballot link as a button`.

### Task 3: Ballot column second on private URL pages

**Files:**
- Modify: `tabbycat/participants/tables.py`: `AdjudicatorDebateTable.get_table` (`:82-96`) and `TeamDebateTable.get_table` (`:136-150`)

- [ ] **Step 1: Implement** in `TeamDebateTable`: when `table.private_url` and `private_ballots_released`, call `add_speaker_debate_ballot_link_column(debates)` right after `add_debate_result_by_team_column(teamscores)`; the non-private `add_debate_ballot_link_column` stays at the end. In `AdjudicatorDebateTable`: when `table.private_url`, call `add_debate_ballot_link_column(debates)` right after `add_round_column`, otherwise at the end as today.
- [ ] **Step 2: Verify manually**: run the server with the override (`run --rm --service-ports -d web python ./tabbycat/manage.py runserver 0.0.0.0:8000`), open a team and an adjudicator private URL at 375px width in the browser pane; the blue "Zobraziť ballot" button is the second column and visible without scrolling. The admin record page still has the link last.
- [ ] **Step 3: Run** `participants results standings` tests; failures must match the pre-existing baseline only.
- [ ] **Step 4: Commit** `Move private URL ballot column next to the opponent`.
