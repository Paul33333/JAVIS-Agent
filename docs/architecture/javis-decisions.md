# Javis — decisions

Why Javis is the way it is. One entry per decision that someone might want to reopen: the question, what was chosen, and why. How things work now is in [javis.md](javis.md), where the § numbers point. "The maintainer" decides when an entry is to change.

## Foundations (2026-11-16)

**One owner per deployment.** Multi-tenancy would have meant designing every mechanism twice before knowing which ones hold up. Data is keyed by owner anyway, so the gate can be opened later (M1).

**Web UI only, no chat channels.** Telegram and Feishu were built and removed within a day. One is unreachable on some networks, the other needs each user to create and configure an app. Web Push (§P3.23) now covers "no tab open" without either. If a channel comes back: Feishu's long connection needs no public URL, but its SDK runs its own event loop at import time and belongs in a thread.

**Thin spine, ordinary tools.** Features forced on every turn (a routing stage, an approval state machine, automatic memory consolidation) were rejected. The harness holds events, one worker and notices; everything else is a command the model may choose. A watch's deterministic condition replaces a triage model; "notify, and the owner says so in the main line" replaces approvals.

**Silence by default (§4).** A turn no person started says nothing unless the agent decides to. The product competes on judgment, and an assistant that talks too much is switched off.

**Follow-ups are one-time.** `dra-later` needs no confirmation because it is Javis's own and fires once. Anything recurring is a proposal the owner confirms (§P3.20): before the rule existed, the model answered "every day" by chaining one-time follow-ups, which nobody had confirmed and which would have ended silently at the first failed turn.

## The main line

**A history window that moves in steps (§1), and no per-turn text in the system prompt (§6b).** The main line never ends and its head is never compacted. Both rules exist for the prompt cache: a window sliding by one turn, or a clock in the prompt, made every turn's prefix new. The cost is that "what changes" needs a place of its own, the turn context.

**Typed and event turns share one system prompt.** Two prompts would have meant two caches that evict each other. What an unattended turn may not do is enforced on the host and told in the turn context.

**The main line keeps no desktop (§P3.21).** A desktop lives for a turn and waits for a person by parking it; the main line must never be parked. An attempt to log in from the main line ended with the desktop deleted the moment the turn answered "tell me when you've scanned".

## Tasks

**Tasks are ordinary conversations (§P3.3).** Alternatives: keep working inline (a reminder waited behind a 20-minute research turn), or in-turn sub-agents (gone with the turn, no place to look). A conversation already has a workspace, a live view, stop, history and follow-up.

**The main line has its own workflow.** Adding "delegate long work" to the research prompt lost to that prompt's "plan, then execute" steps, so the steward workflow replaces it.

**Connectors follow the turn that started the task (§P3.9).** Options were read-only always, full always, or by origin. By origin, judged on the host: a task the owner asked for may act as they would, and one started because a web page changed may not. The same reasoning runs through `send` (§P3.36), `retry` (§P3.37) and `answer` (§P3.39).

**One writer per workspace, one writer of memory.** A change to a deliverable is sent to the task; a task reports what it learned and the main line writes it down. `from_javis/` (§P3.35) is the only exception, and it is additive.

**Deliverables are references (§P3.19).** A prompt rule about paths was considered (A), and so was nesting task workspaces inside the main line's (C: docker-only, two writers, the naming problem stays). Chosen (B): one name, `tasks/ID/PATH`, resolved and checked on the host.

**Task → Javis is a pull (§P3.35).** A push would grow the one workspace that never ends.

**The main line's workspace is swept by place (§P3.6).** The main line never ends, so its workspace only grew (540 MB after three weeks: recurring work's files, scratch, reading copies, a package cache). A model turn deciding file by file what to keep could not keep up: erring on keeping, it set aside whatever memory mentioned in a folder nothing ever left, and once deleted copies still in use. Where a file is now decides how long it lives, and the host removes it; recurring work moved into its own task, so its files never reach the main line. Judgment is left where only it helps: whether a `research/` topic is finished.

**Javis may answer a task, but only with material and clarification (§P3.39).** A task used to stall on something only Javis had. Letting an event turn instruct a full-access task is exactly what §P3.36 forbids, so the exception is as narrow as it can be made on the host: that question, alone, as the output of the task's own command, never an approval.

**What the owner does in a task never wakes Javis (§P3.38).** An event was the first idea. A main-line turn for it costs tens of thousands of tokens, re-verifies what the owner has just read, and may even notify them about it. It is recorded for the next turn instead.

**A cut-short task is carried on, not restarted (§P3.37).** A restart used to begin a *new* task from zero, and in an event turn, so read-only. The retry message is written by the host, not the model, which is what lets it keep the owner's access.

**A task ends when its answer is out (§P3.41).** It used to end with its clean-up, and one stuck backup command kept a finished task "running" for over ten minutes.

## Trust boundaries

**A relay instead of a filtering proxy (§P3.25).** Unattended turns must reach read-only tools of connectors that hold the owner's credential. Reading request bodies in the docker proxy worked there and nowhere else; a host-side marker cannot be used inside a pipeline; pointing e2b's traffic at a proxy of ours needs our CA in every sandbox. With the relay no credential is in the sandbox or on a proxy rule at all, so there is one mechanism on both backends, and it fails closed. Without a reachable relay the connectors are unavailable rather than open.

**Only runs the owner started use the browser profile (§P3.22).** A logged-in browser is a credential. Storing it on the host at all was a decision of its own: one zip per owner, owner-only.

**Push: the notice's text, encrypted, and no gate on the host (§P3.23).** A bare "you have a notice" makes every notice a click, and the push service cannot read the payload. Whether to show it is known only on the device: the server once believed no page was open while the owner was typing in one.

**A password change drops push subscriptions.** Otherwise a lost device keeps receiving notices.

**The API key reaches no account's data (security.md, 2026-11-25).** It used to see everything, and the setup script had put it into the public web bundle.

## e2b

**Pause and resume, not snapshots (§P3.27).** Per-turn snapshots grow with the directory, and the main line's grows forever. A full pause (resume ~1 s) with our own clean-up was chosen over a filesystem-only pause (resume ~4 s, a clean reboot): four times faster, and the clean-up keeps the docker contract. Volumes were not available.

**Backups at most daily, and only with a bucket; nothing idle is killed without one.** A paused sandbox costs no compute; killing the only copy would lose work.

**One paused desktop per owner; a second run gets a fresh one (§P3.28).** Queueing for the desktop could hold a task for a long time. Tabs stay as they are at turn end, so the next turn can continue on the page.

**Measure before budgets (§P3.29).** Raw tokens and minutes, not prices: prices change. Limits follow the numbers.

## The interface

**The status light means something (§P3.16, §P3.32).** For an always-on agent the most useful thing a mark can say is whether it is there, busy, or wants you. Amber is reserved for "needs you", and it is read from what actually waits: a notice that was read is not a question that was answered.

**The look is one system ([design.md](design.md), 2026-11-24).** Two earlier looks (a HUD core, then a remapped cool palette) were replaced whole rather than patched.

**Ratings are data (§P3.24).** Two buttons and a note. They never start a turn; what Javis learns it writes into its own file, and what the owner asked for explicitly outranks it. No buttons on the system notification: the service worker has no login.

**A mini window, not a desktop pet (§P3.33).** The useful part is seeing the state without switching; a native app means signing and packaging for each platform.
