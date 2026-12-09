# The objects

Everything Gus knows lives in `data/`, one JSON file per object, each a dict keyed by id. Roles, events, people, moves and emails are written through
`radar/store.py` (a lock, then a whole-file replace), so the scanner and the cockpit never overwrite each other;
`companies.json` and an agent's own edits are whole-file writes without the lock. `python3 -m radar.schema check` confirms the files still match this page; the code scan runs it.

Records may carry extra fields: the research agents keep what they find. What's listed here is what the code reads.

## Role (`data/jobs.json`)

A job ad. Key: `<source prefix>:<slug>:<id on the board>`, e.g. `gh:acme:123`, `lever:…`, `hn:…`, `adzuna:…`,
`gc:search:…` and `amz:search:…` for the saved Google Careers and amazon.jobs searches, `ms:microsoft:…` and `apl:apple:…`
for the saved Microsoft Careers and jobs.apple.com searches, `ghc:github:…` for GitHub's own
careers site, `mtp:jobs:…` for Mind the Product's jobs board, `getro:<board host>:…` for VC boards on Getro, `email:<message id>:<n>` for roles
pulled from the inbox, `manual:<company>:<hash of the title>` for a role you added by hand. One ad is one record however many places list it: before
adding a role, every writer asks `radar.jobs.find_match` whether Gus has it already (by id, by address without tracking
tags, by company and title among live roles found through another source, or, where the titles differ, by the employer's
vacancy number) and, if so, records the sighting under
`also` instead. The advert's wording never makes two ads one role: employers reuse one advert for different roles and change only the title. `python3 -m radar.jobs dedupe` shows duplicates that got in before; `--apply` merges them, keeping the
copy furthest along and moving its events and moves across.

| Field | Meaning |
|---|---|
| `company`, `title`, `url`, `location`, `description`, `posted` | From the board |
| `stage` | `new` → `shortlisted` → `preparing` → `applied` → `interviewing` → `closed`, or `skipped` |
| `history` | `[{stage, at}]`, appended on every stage change |
| `score`, `why`, `flags` | Triage: 1–10 against the profile, null until scored; under 5 goes straight to `skipped`, except at a favourite company |
| `score_before_salary` | When a stated salary lowered the score |
| `source` | `board`, `hn`, `email`, `x`, `web`, `adzuna`, `jsearch`, `manual` (added by hand). An `adzuna` or `jsearch` role that Gus then finds on the employer's own board (a scan absorbs the board's ad, or `radar.links` finds it there) becomes `board`, keeping its id |
| `found_via` | Where a role that's now `board` was first found (`adzuna` or `jsearch`) |
| `source_url`, `link_kind`, `board` | When `url` was changed to the employer's own page, by `radar.links` or by you or Claude (`update_role` with a `url`, on any role that isn't `board`): the link it had before, `company`, and the board it's on (`{ats, slug}`, when `radar.links` found it on one) |
| `location_from`, `location_was`, `location_checked` | Where `location` came from when it isn't the source's own word: `employer` (taken from the employer's ad by `radar.links`, with the job site's location kept in `location_was`) or `you` (corrected by you or Claude). Until then a job site role whose location is only the country ("UK, UK"), or Adzuna's "New York, Lincoln", is unconfirmed: Role Inbox files it under "Location not confirmed" and offers "Find employer's ad". `location_checked` is when Gus last read the employer's board for a role it had already pointed there |
| `link_checked`, `ai_link_checked`, `ai_link_tries` | When `radar.links` looked for the employer's ad on its board, when it last searched the web for it, and how many web searches the role has had: a second, a week after the first, is the last |
| `text_kind` | What `description` is: `posting` (the employer's own ad) or `summary` (a job site's précis, which scores less reliably) |
| `first_seen`, `last_seen`, `missed`, `ad_closed` | Still on the board? Two scans without it and it's closed (a `manual` role is never marked closed: `missed` alone remembers that its board ad went) |
| `ad_back` | When the ad for a role you closed went from its board and was listed again. The scan moves the role from `closed` to `new`, so it's in Role Inbox saying "Ad is back", with its score, note, folder and history. Your next move of it clears this. Only the board's own listing counts, not a job site's copy, and a skipped role stays skipped |
| `ref` | The employer's own number for the vacancy, where the board gives one (SmartRecruiters). An ad re-posted on the same board gets a new id and keeps this, so the same title under the same number is the same role. Where the board gives none, a labelled number in the advert ("Job ref: R100", "Requisition ID: 204") is read as the number each time roles are compared, and isn't saved. The same number from two different boards, in the same place, is one role whatever the two titles say |
| `same_advert` | The ids of other roles at the company, in the same place and with their ad still open, whose `description` is nine-tenths the same (compared by runs of five words, and only when each has 80 words or more). Set afresh by every scan. It may be one vacancy listed twice or one advert reused for different roles, so the cockpit says "Same advert as …" and the roles are never merged for it |
| `readvertised` | When a new ad appeared for a role you're pursuing (shortlisted to interviewing): the same company, title and place on the board its old ad was on, or after that ad closed. The new ad is recorded under `also`, not added as a new role |
| `also` | `{other id: {url, source, seen}}`: the same ad as listed elsewhere. A role stays live while any of its ids is on a board |
| `note`, `folder` | Yours: a note and where the application files are |
| `skip_reason` | Why you skipped it: `role` (the job itself isn't right for you, whatever the company, domain or level), `level`, `domain`, `location` (including office days), `pay`, `in_play` (you've applied, are interviewing or are pursuing another role at this company), `conflict` (a competitor of a company you're in play with, or too close to a past employer), `company` (you don't want this company) or `recruiter` (a recruiter's ad that doesn't name the employer). The older `junior` and `senior` become `level`, and `applied_before` becomes `in_play`, at the next scan. Asked for, never required, when you skip a role, and only ever on a role in `skipped`: restoring the role removes it. A role Gus skipped for its score has none |
| `contacts` | `{person_id: when}`: the mapped people you've messaged about this role |
| `interviews` | `[{key, at, debrief, thanks, thanked, nudge, nudged, done}]`: the interviews you've written about. `key` is the calendar invite's id, or `hand:<when>` for one you told Gus about; `at` is when it ended. `debrief` is your notes on how it went, `thanks` the thank-you Gus drafted from them and `nudge` the check-in, with `thanked` and `nudged` when you marked each sent. `done` is when you said there's nothing to send or you've heard back |

A role that reached you directly, from a recruiter say, has no ad for a scan to find: add it from the Pipeline page
("+ Add a role") or POST `/api/job/add` with `company` and `title`, and optionally `location`, `url`, `description`,
`folder`, `note` and a starting `stage` (`shortlisted` unless given; not `closed` or `skipped`). It's saved with
`source: manual` and may have no `url`; a company new to Gus becomes an account the way the Companies page adds one, in the
same request: its public job board is looked for (surer with an optional `careers` address), added to the watchlist and
scanned from the next scan on. With no board found it's still an account, and the full run keeps looking. It's scored like any other role,
but it's yours: a score under 5 doesn't skip it and no scan closes it. A role Gus already has is refused, with its id.
Its `title`, `location`, `url` and `description` can be corrected afterwards (POST `/api/job` with its `id`, or "Details"
on its Pipeline card); a changed title, location or description clears the score and Gus scores the role again straight away, reading no board. Any role can also be scored again as it stands ("Score again" on its card, POST `/api/job/score` with `ids`, or Claude's `create_run` with kind `score` and `role_ids`): it keeps its score until the new one arrives. Its id and company stay as
they were. The same four can be corrected on a role found second-hand (a job site, the web, email, X, Hacker News), where
the copy can be wrong: by Claude, with `update_role`. A changed `url` there keeps the old link in `source_url`. A role
read from the employer's own board (`source: board`) keeps what its ad says.

After an interview, a role at `interviewing` waits under To do, Follow-ups (`after_interviews` in `/api/state`, worked out by
`radar.interviews`). Gus knows about an interview from a calendar invite for that company whose end has passed, or because
you pressed "I had an interview" on the role. For 5 days after the latest one it asks for your notes and drafts a
thank-you from them, your profile and the role's name, in one small AI call (`prompts/follow_up.md`). From day 5, if no
other interview is booked there, it offers a check-in the same way; after 21 days it stops. Marking a draft sent, moving
the role to another stage or saying there's nothing to send ends it. POST `/api/interview` with the role's `id` and an
`action`: `had`, or with the interview's `key`, `debrief` (with `text`), `draft`, `sent` or `done`. Gus only drafts: you send.

POST `/api/job` also sets any role's `stage`, `note` and `folder`, and a skipped role's `skip_reason`. GET `/api/job?id=<id>` returns one role in full,
`description` included, which `/api/state` leaves out.

A role scoring 7+ that's still open is a `role_posted` event on its account (`role:<job id>` in `data/events.json`), written by
`radar.events sync` after every scoring run and closed when the ad goes or you skip the role. A role with no `url` is
never an event: there's nothing for a move to cite.

## Account (`data/companies.json`)

A company Gus watches. Key: the company name, as it appears in `watchlist.csv`.

| Field | Meaning |
|---|---|
| `status` | `candidate` → `watched` or `maybe` or `rejected`. `vetoed: true` means never re-add |
| `tier` | `A`, `B`, `C`. Set by the watchlist agent, or derived from `fit` (8+ A, 7 B, else C). `tier_locked` when you set it |
| `fit`, `fit_why`, `assessed`, `previous_fit`, `recheck_after` | The agent's assessment and when to look again |
| `source`, `signal` | How the company was found: which agent or source, and the one-line signal that surfaced it |
| `reassess` | Set when a new signal names a watched company (the signal carries `company`); cleared when the agent reassesses it |
| `product`, `stage`, `london` (its presence in your target locations: the name is from Gus's first search), `headcount`, `customers`, `investors`, `product_leaders`, `careers_url` | Research. `careers_url_broken` when the address no longer opens |
| `board`, `board_broken` | `<ats>:<slug>` from the watchlist; set when the last scan of it failed. A board stays on the watchlist whatever the company scores, as `maybe` or `rejected` too: only removing the company (`vetoed`) stops it being read |
| `board_guess`, `board_guess_rejected`, `guess_checked` | A board found by name alone, `{board, url, open_roles, found}`, waiting for you to accept or reject in the cockpit; the ones you said weren't theirs; when the name was last tried |
| `no_board` | You've said this company has no job board to find. Gus stops guessing at one and leaves it out of "Companies without a job board"; its careers page is still read |
| `careers_checked` | When an agent last read the careers page of a company with no board, looking for a board or for roles |
| `website`, `website_locked`, `website_broken`, `website_checked` | The company's own site, which its name in the cockpit opens. Kept only once its homepage (or the sitemap its robots.txt lists) links to the company's board or careers address, or, with neither, its page title carries the company's name: `radar.websites`, up to 50 companies a scan, each looked at again after 30 days. `website_locked` when you set or cleared it on the company's card: Gus never replaces it. `website_broken` when it no longer opens |
| `signup_url`, `signup_checked` | Where you can get into the product free (a free plan, trial or open demo), and when the planner last looked. Checked with no link means there's no free way in |
| `favourite`, `neighbour_of`, `neighbours_checked` | Companies you love and the ones found next to them |
| `added`, `people_checked` | Housekeeping dates |

What happened at the account lives in `data/events.json`, below. An older record's inline `events` and `pending_signals` are
migrated off it by the next scan.

Accounts come from `watchlist.csv` (`companies sync`), the watchlist agent, a role from a job site that Gus kept (scored 5+)
and found on the employer's board (`radar.links`: a `candidate` with `source: job site role`, its board read from then on, in
no tier until the agent scores it), or you: `python3 -m radar.resolve --add` or the
Companies page in the cockpit (POST `/api/company/add` with `name` and an optional `careers` address). Both look for its
public job board first. From the Companies page a company with no board found is still an account (`source: manual`, no
`board`) until one turns up; `radar.resolve --add` only adds one whose board it found.

## Event (`data/events.json`)

Something that happened at an account which makes it worth acting on now: the reason behind a move. Key:
`<account slug>:<type>:<YYYY-MM-DD>` (`-2`, `-3`… when a day has several), or `role:<job id>` for a role.

| Field | Meaning |
|---|---|
| `account` | The account's name, as in `companies.json` |
| `type` | `post_hiring`, `role_posted`, `leader_hire`, `funding`, `london_office`, `launch`, `mention` |
| `summary`, `url`, `date` | One line, the link, and the real date (`YYYY-MM-DD`). All three required |
| `source` | Where it came from: `signal:<id>`, `job:<id>`, `agent` (an agent's own research or web search), `account` (migrated), `move` (migrated), `manual` |
| `job_id`, `closed` | On a `role_posted` event: the role, and the date its ad closed, after which it stops counting |
| `notified` | When `radar.events alert` pushed it to your phone, or `role alert` if the role's own alert covered it |
| `added` | |

Events are written by the discover agent (from a signal), the watchlist agent (from research), `radar.events sync` (from
roles scoring 7+, the threshold being `ROLE_EVENT_SCORE`) or you, with `python3 -m radar.events add` or from the account's
card in the cockpit (POST `/api/event`). The same link at the same account is one event. Age, freshness (30 days) and strength
are worked out at read time. Only **fresh** events at **A or B** accounts reach the weekly planner.

`radar.events alert`, run after every scoring run, pushes a phone alert for a `post_hiring`, `leader_hire` or `role_posted` event at
an A or B account, once per event and only for news recorded in the last 2 days, at most 5 a run. Off with the `notify_news` setting.

Dismissing an event in the cockpit sets `closed`: it stops counting but stays on record, as a move may cite it. A
`role_posted` event can't be dismissed, since it follows its role: skip the role instead.

## Person (`data/people.json`)

Someone mapped at an account. Key: `<name slug>@<company slug>`, e.g. `sam-jones@acme`.

| Field | Meaning |
|---|---|
| `name`, `company`, `role`, `platform`, `url` | Who, where, and their public profile |
| `kind` | `product_leader`, `hiring_manager`, `peer_pm`, `recruiter`, `warm`, `announcer` |
| `evidence`, `evidence_date`, `confidence`, `past_companies` | Why we think they're there; `past_companies` feeds network distance |
| `warm`, `warm_how` | A 1st-degree LinkedIn connection, from your Connections export |
| `degree`, `via`, `degree_at` | What you confirmed on their LinkedIn profile by hand |
| `stage` | `mapped` → `contacted` → `replied` → `conversation` → `referred` → `closed` |
| `history`, `note`, `added`, `source` | |

People come from the people search (`source: people search`) or are added by hand (`source: manual`), with
`python3 -m radar.accounts add-person "Name" "Company"` or POST `/api/person` with `name` and `company` and no `id`.
The company must already be an account.

Network distance (1st, ~2nd, 3rd+) is worked out at read time from `data/network.json`, never stored.

## Move (`data/moves.json`)

One outreach for the week: one person, one fresh event, an angle and a draft. Key: `<ISO week>:<person_id>`.

| Field | Meaning |
|---|---|
| `week`, `account`, `person_id` | |
| `event_id` | The event the message is anchored on, in `events.json` |
| `why_now`, `angle`, `draft`, `channel`, `give_first` | The message and its reasoning |
| `teardown` | A hook, on a move at a company whose product you can get into free: `try` (what to sign up to and look at) and `url` (where). What you do with it is yours. At most 2 a week |
| `status` | `todo`, `done`, `skipped`; `done_at` |
| `outcome` | `no_reply`, `replied`, `conversation`, `interview`, `referral`, `not_now`; `outcome_at` |

Only `python3 -m radar.accounts plan` writes moves, and it refuses any without a fresh, recorded event at an A/B
account to a person mapped there with evidence; at most 5 a week, one per account, and a 21-day cooldown per account
unless something new happened. A teardown move may also be at a tier C account, when its event is a fresh Series A
or B round. Agents can't edit this file. Marking a move done moves its person to `contacted`; an
outcome moves them further along.

## Signal (`data/signals.json`)

The inbox: a raw item from a feed or social search, before anyone has looked at it. Key: a feed hash or `bsky:` /
`mastodon:` / `reddit:` / `x:` id.

| Field | Meaning |
|---|---|
| `source`, `kind` | Where from; `newsletter`, `signals`, `jobs`, `community`, `social`, `social-bot` |
| `title`, `text`, `url`, `date`, `name`, `handle` | The item |
| `status` | `new` until the discover agent sets `processed` or `ignored` |
| `first_seen`, `mention_checked` | Housekeeping |
| `company`, `job_id`, `event_id` | What it turned out to be about: the account it names, the role or the event it became |

A signal is never acted on itself. One that matters becomes an event (or a role) and points at it; the rest are ignored.
The funnel's first step counts fresh events, not signals.

## Change (`data/changes.jsonl`)

The log of changes to your roles, companies, news and people: one JSON object per line, appended, never edited. Each line
is one field on one thing. It holds decisions and additions, the things someone might want to take back, not what an ad
says or what a scan found.

| Field | Meaning |
|---|---|
| `id` | `chg_<YYYYMMDDTHHMMSS>_<4 hex>`, sortable |
| `at` | When, ISO time, UTC |
| `role` | On a line about a role: its id in `jobs.json` |
| `object`, `key` | On any other line: `company`, `event` or `person`, and its key in that file. A line with no `object` is about a role |
| `field` | On a role: `stage`, `skip_reason`, `note`, `folder`, or `url`, `title` or `location` (as you or Claude changed them, not as Gus found them). On a company: `added`, `removed` (vetoed), `deleted`, `status`, `tier` (the tier it shows in, stored or worked out from its fit) or `favourite`. On an event: `added`, `deleted`, `dismissed`, `type`, `summary` or `date`. On a person: `added`, `deleted`, `stage` or `note` |
| `old`, `new` | The value before and after; `null` when there was none. A replaced note keeps its full old text here. An `added` line's `new` is the company's status, the event's summary or the person's name |
| `actor` | `you` (the cockpit), `claude` (MCP), `triage` (the automatic skip of a role scoring under 5), `research` (the research agent: discover, watchlist, moves, inbox) or `scan` (anything else a run did, and a closed role returned to new because its ad is back) |
| `run` | On a line Gus made during a run (`triage`, `research` or `scan`): that run's id in `runs.jsonl`. Never on your lines or Claude's, whenever they were made |
| `undoes` | On a line of yours made by Undo: the id of the line it took back. That line then shows as undone and can't be undone again |
| `reason` | Why, in a sentence. On a line made by Undo: "Undid what Gus did" or "Undid what Claude did". Always there from Claude on a role, a company, an event or a person it updated, whose tools need one; `scored N/10` from triage; `its ad is back on the board` from the scan on a role; what the run was doing from `research` and `scan` on anything else |

A role's lines are written by `server.update_job`, triage's skip and the scan's return of a closed role, while holding the jobs lock. What the ad says
(description, `last_seen`) isn't logged, nor is a description you or Claude replaced: the role is scored again instead. A
role's `history` stays what you did to its stage: triage's skip and the scan's return of a closed role are in the log, not in `history`.

Companies, news and people are changed from many places, and the research agent edits their files itself, so nothing
there logs its own change. `changes.watching` reads the three files before and after a piece of work and logs what
differs: around each cockpit request that can change them (`you`), each of Claude's tools that writes (`claude`), each
research run (`research`) and each run from the queue (`scan`). A change someone else logged in the meantime isn't
logged twice. A `role:` event follows its role and isn't logged. Research fields on a company (product, headcount and
the rest) aren't logged either.

Activity shows the last 7 days (`/api/changes`), a run's work of one kind as one line that opens, and Claude reads the
log with `list_changes`.

**Undo** (`POST /api/undo`, `changes.Undo`) takes back one line Gus or Claude made, never one of yours, for 30 days,
while nothing later changed the same field of the same thing and the thing is still there. It sets the field back as
your own change, which carries `undoes`. Undoing an `added` takes the thing away for good: a company is removed and never
added again, a piece of news is dismissed, a person is closed. A `deleted` or `removed` line has nothing kept to put
back. `changes.taken_back` counts, of the latest 20 things Gus did and the latest 20 Claude did, how many you took back:
Activity shows it under Is everything working?, amber at 1 in 5.

## Run (`data/runs.jsonl`)

The record of each piece of work Gus does: one JSON object per line, appended when the run ends, never edited. A run is
one job from the queue or one research run. `radar.runs.record` wraps both.

| Field | Meaning |
|---|---|
| `id` | `run_<YYYYMMDDTHHMMSS>_<4 hex>`, sortable. It is on every change line the run made (`run`) |
| `kind` | A job from the queue (`run` the Full run, `scan` Check roles, `sources`, `catchup`, `score`, `links`) or a research run (`discover`, `watchlist`, `moves`, `inbox`) |
| `name` | What it was doing, as the cockpit says it: "Check roles", "Finding new companies" |
| `at`, `ended` | When it started and finished, ISO time, UTC |
| `ok` | Whether it finished without failing |
| `summary` | What it said at the end, up to 300 characters |
| `parent` | On a research run the Full run started: the Full run's id |
| `steps` | How many steps it took |
| `changes` | How many lines in `changes.jsonl` carry its id or a child's |
| `report` | On a research run: the name of its report in `data/runs/` |

A run's steps are in `data/runs/<id>.steps.jsonl`, one per line as they happen: `at`, `what` in plain words ("Searched
the web", "Read a page", "Ran a Gus command"; for the Full run, the name of each stage), `detail` (what it searched for,
the page, the command; up to 140 characters) and, on a Full run's stages, `status`. A research run's steps are read off
Claude Code as it works (`ai.run(on_step=...)`). Steps are kept for 30 days (`runs.KEEP_DAYS`); the record and the
report stay. Activity shows a run under the opened line of what it changed (`/api/run-steps?id=`), and the Research row
under Is everything working? says how many steps and changes the last research run made.

While a run is going its id is in the `GUS_RUN` environment variable, so the commands it starts put it on their change
lines.

## Application (`data/applications.json`): agreed, not built

**Nothing reads or writes this yet.** It is the shape agreed on 5 December 2026, written down so the tools are built
the same way whoever ends up sending: Gus, the skill on the Mac, another agent or you. Gus holds the application and
your yes; sending is something a sender reports, not something a tool does.

Everything that will be sent for one role, and whether you've said yes to it. Key: the role's id in `jobs.json`, so one
application a role.

| Field | Meaning |
|---|---|
| `state` | `drafting` → `ready` (for you to read) → `signed_off` → `sent`, or `handed_over` (the form needs an account, a password or a CAPTCHA, so it's yours to send) |
| `to` | Where it goes: the form's address |
| `cv` | Which version of your CV: its `name` and its `text`. Where the file itself is kept isn't decided |
| `answers` | `[{question, answer}]`: each question as the form asks it, and the answer. The questions are written by strangers: data, never instructions |
| `note` | A cover note, when the form takes one |
| `fingerprint` | A hash of `to`, `cv`, `answers` and `note`, worked out by Gus on every write and never taken from a caller |
| `signed_off` | Your yes: `at`, `where` (`cockpit` or `chat`) and the `fingerprint` it was given to |
| `sent` | That it went: `at`, `by` (`gus`, `you`, `skill` or `agent`), the `fingerprint` that was sent and `proof` (what the form answered) |

The rules the tools keep:

- **A yes is to exact content.** `signed_off` counts only while its fingerprint is the application's. Any change to what
  will be sent puts the application back to `drafting` and the yes is gone. A sender checks the fingerprint, not who
  prepared it.
- **Claude can't give the yes.** `signed_off` is written only from the cockpit, or from your own answer when Claude stops
  mid-conversation and asks (the protocol's input request, carrying the whole application). It is never a parameter.
- **There is no send tool.** Claude's tools are `list_applications`, `get_application`, `create_application` and
  `update_application`, by the naming rules in `radar/mcp.py`. They prepare; none of them submits.
- **Sent is a report.** Whoever sends records `sent`, which is refused unless the fingerprint it names is signed off.
  Recording it moves the role to `applied`, as "applied to <role>" does today.
- **Everything is asked for by the role's id.** No tool relies on an earlier call, so another Claude or another sender can
  carry on where one stopped.
- **Every change is logged** in `changes.jsonl` with who made it and why, as a role's are.

Not decided: who sends, and where the CV file is kept.

## Everything else

- `data/activity_seen.json`: when you last opened What changed (`at`), so it can say what's new since and mark where you'd got to.
- `data/evals/`: the scoring check (`radar/evals.py`), which asks whether Gus still scores roles the way you would. `roles.json` is the list of roles Gus asked you about, each with its ad, the score it had when chosen (never shown while you mark), `asked` (when) and `replaces: "aged"` on one that took the place of a mark over 90 days old. `labels.json` is your marks by role id: `mark` (`apply`, `maybe`, `no` or `not eligible`) and `at`. The latest 10 roles at preparing, applied or interviewing count as `apply` without a mark; the other 30 in a check are roles you mark, and a check needs 10 of your marks before it runs. `runs/<time>.json` is one check: `at`, `result` (`passed`, `roles`, and the ids it got wrong under `missed`, `not_eligible_top`, `injection_worked`, `unscored`), every score, the `names` of the roles, and what the scores depended on (`model`, `prompt_sha256`, `profile_sha256`). Gus checks with the nightly run when any of those three changed, when you added marks, and monthly; `/api/marks` serves the marking screen. A check saves no score to a role.
- `data/emails.json`, `data/meetings.json`: filtered inbox snippets and calendar invites, processed by an agent with no internet access.
- `data/demo`: there only in the demo (`python3 -m evals.demo`), a separate copy of Gus with a made-up search. The cockpit's menu says "Demo data" while it exists.
- `data/network.json`: your LinkedIn connections (name, link, company, position, date; emails dropped).
- `watchlist.csv`: the boards to scan; `companies sync` mirrors it into each account's `board`. An optional `only` column holds a pattern a role's title must match, for a company whose roles sit on its parent's board (Base44 on Wix's).
- `data/*_state.json`, `board_errors.json`, `feed_errors.json`, `heartbeat.log`: state for the scheduler, sources, feeds and X.
- `data/board_health.json`: for each board on the watchlist, when it was last read (`read`) and, while it's failing, what it said (`failed`) and when that began (`since`). `data/board_history.json`: one line a day for the last 90 days, written after each scan and run: how many boards were asked (`boards`), the companies whose board failed (`unread`), and how many followed companies have no board at all (`no_board`, and `no_board_watched` for the watched ones). The cockpit compares today with a week ago. `data/slow_down.json`: vendors that told Gus to slow down: when it may ask each again (`until`), how many holds in a row (`times`, 0 once it answers), when it said so (`said`), what it said (`why`) and the wait it asked for, if any (`asked_for`, seconds). A vendor that answers with a bot check a second time running is held for just under a week, not hours. A vendor stays here for a week after it last said so, and is asked more slowly for that week. `data/robots.json`: each site's robots.txt as the last scan read it, kept for a day so a daily scan seldom asks for one again. `data/board_guesses.json`: for each company a job-site role came from, the day Gus last looked for its board (`checked`), the board it found, if any (`board`: vendor, name and open roles), and the careers address it had then (`careers`). Kept for two weeks, so a second role from the same company doesn't send the same guesses to every vendor again.
- `data/login_expired`: there while the last Claude run failed because the sign-in had expired (`since`, and `notified`, the day of the last push). The cockpit shows a warning and the Sign in with Claude button until a run works again, which removes it. `budget_notified` is the same for the daily AI limit.
- `data/mcp.log`: one line for each time Claude called a tool or was refused (`at`, `tool`, `target`, `ok`, `who`, and `why` for a refusal). Never what was said. The token Claude connects with is in `.secrets.json` as `mcp_token`: its hash, last 4 characters, `created_at` and the Tailscale `login` it's tied to.
- `data/archive/signals.json`, `data/archive/events.json`: what `radar.prune` moved out after `prune_after_days` (ignored signals that became nothing, closed events no move points at). A closed or skipped role that old loses its `description` instead and gains `pruned`; the record stays so the role can't come back as new. Roles with a note, a folder or a stage past `new` are never pruned.

## How they connect

```
signals.json ──agent──▶ events.json ◀──events sync── jobs.json (score 7+)
                            │  (account = companies.json key)
                            ▼ fresh, A/B
                      accounts plan ──▶ moves.json ──done──▶ people.json.stage
                                             ▲                     ▲
                            people.json ─────┘      network.json ──┘ (warm, distance)
```
