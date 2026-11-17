---
name: stop-slop
description: Remove AI writing patterns from prose. Use when drafting, editing, or reviewing text to eliminate predictable AI tells.
metadata:
  trigger: Writing prose, editing drafts, reviewing content for AI patterns
  author: Hardik Pandya (https://hvpandya.com)
---

# Stop Slop

Eliminate predictable AI writing patterns from prose.

## Voice pass (Sonnet)

Applies to every prose deliverable that lives in a FILE (docs page, README, MR
description drafted in a file, any .md going outward), and to any MR description,
GitLab comment or chat message longer than about three sentences. Chat replies skip
it: the voice-display hook (`~/.claude/hooks/voice-display.py`, Sonnet) already rewrites
assistant messages on display, so chat prose gets the rules pass only. Short messages (three sentences or fewer) also get the rules pass only.

**Files: automatic (hooks).** Any Write or Edit of a `.md` file inside a git repo with
120+ prose words (not the config repo, the notes folder, `~/.claude`, a scratchpad, a
changelog or an archive) runs `~/.claude/hooks/voice-md-pass.py`. It fills
[references/voice-pass-prompt.md](references/voice-pass-prompt.md) with the voice
profile, runs Sonnet via `claude -p`, writes `NAME.voice.md` and
`NAME.voice.dropped.txt`, runs the fact check (nothing new in numbers, paths, URLs, refs,
inline code or code fences; headings, link targets and front matter identical), records a
marker and exits 2. Do not spawn an agent for the file pass. When the hook reports:

1. Read the Dropped list and restore anything the reader needs, editing the sibling.
2. If the check passed, adopt the sibling: Write its content over `NAME.md` (Write, not
   `cp`, so the marker records it). If it failed, keep the original and borrow from the
   sibling sentence by sentence, only where every fact, name, number, command, path and
   qualifier is unchanged. Fenced code, commands and identifiers always come from the
   original. Edits made while the sibling exists only refresh the marker.
3. Delete both sibling files: `rm -f NAME.voice.md NAME.voice.dropped.txt`.
4. Run the rules pass below over the result.

`voice-commit-guard.py` (PreToolUse, Bash) refuses a `git commit` whose staged `.md`
content has no matching marker, or while a sibling is still on disk. A later
substantive edit (over 10% of the words) runs the pass again; minor edits only refresh
the marker. `VOICE_PASS_SKIP=1` turns the file hook off.

**Messages (MR description, GitLab comment, long chat message).** Write the text to a
file and run `python3 ~/.claude/hooks/voice-text-pass.py FILE --channel "MR description"`
(or `"GitLab comment"`). It prints the rewrite, the Dropped list and a both-ways fact
check, and marks the original and (when it adds no fact) the rewrite as passed. The
commit guard blocks `glab mr|issue` writes and `glab api` note, issue, MR and work-item
writes whose body is over three sentences or 60 words without a marker. Post the
original or the printed rewrite unchanged; edited text needs its own run. An identical
re-run of a blocked command passes, for genuine exceptions.

Fixtures: `python3 ~/.claude/hooks/tests/test_voice_guard.py`.

## Reporting

Run silently. Apply the rules, make the fixes, and report back exactly ONE line:
either "stop-slop: clean (score N/70)" or "stop-slop: fixed X items (score N/70) -
<five-word gist>". Do not narrate the rubric, the dimensions, the per-item
reasoning, or quote before/after text unless a fix changes meaning (then one
short clause). The detailed scoring stays internal.

## Core Rules

1. **Cut filler phrases.** Remove throat-clearing openers, emphasis crutches, and all adverbs. See [references/phrases.md](references/phrases.md).

2. **Break formulaic structures.** Avoid binary contrasts, negative listings, dramatic fragmentation, rhetorical setups, false agency. See [references/structures.md](references/structures.md).

3. **Use active voice.** Every sentence needs a human subject doing something. No passive constructions. No inanimate objects performing human actions ("the complaint becomes a fix").

4. **Be specific.** No vague declaratives ("The reasons are structural"). Name the specific thing. No lazy extremes ("every," "always," "never") doing vague work.

5. **Put the reader in the room.** No narrator-from-a-distance voice. "You" beats "People." Specifics beat abstractions.

6. **Vary rhythm.** Mix sentence lengths. Two items beat three. End paragraphs differently. No em dashes.

7. **Trust readers.** State facts directly. Skip softening, justification, hand-holding.

8. **Cut quotables.** If it sounds like a pull-quote, rewrite it.

9. **Format by content, not by habit.** No bold labels on list items, no headings on short text, no lists where a sentence would do. Straight quotes only. See [references/structures.md](references/structures.md).

10. **Cut chat residue.** No send-offs, offers to help, "In conclusion" wrap-ups, or disclaimers about what you can't know. The text ends when the content ends.

11. **Write for the reader who is already there.** Do not re-explain what the reader set up, asked for, or already knows. No borrowed authority ("experts agree", "it is widely known").

12. **Write plainly.** Short sentences, everyday words. Prefer the common word over the technical one when both are accurate ("use" not "utilise", "set up" not "instantiate" in prose). Spell out an acronym on first use or drop it. One idea per sentence. Keep every fact, name, number, and file path exact; never touch fenced code blocks, commands, or identifiers.

13. **British English.** Spelling and idiom: organise, favour, licence as the noun, "whilst" is fine, "sort out", "have a look". Match the voice in `~/.claude/voice-profile.md`, your own copy (bootstrap.sh seeds it from [references/voice-profile.md](references/voice-profile.md), which is the fallback).

14. **Simplified Technical English (STE100), flavoured mode.** Structure follows ASD-STE100: 20 words or fewer per instruction, 25 per description, one instruction per sentence, no phrasal verbs ("start" not "spin up", "contact" not "reach out"), no semicolons, the verb not the noun form ("analyse" not "perform an analysis"), simple tenses, noun clusters of three words at most. Vocabulary rules are advisory. Hedges and conditions keep their exact strength: "may have failed" never becomes "failed". See [references/ste100.md](references/ste100.md).

## Quick Checks

Before delivering prose:

- Any adverbs? Kill them.
- Any passive voice? Find the actor, make them the subject.
- Inanimate thing doing a human verb ("the decision emerges")? Name the person.
- Sentence starts with a Wh- word? Restructure it.
- Any "here's what/this/that" throat-clearing? Cut to the point.
- Any "not X, it's Y" contrasts? State Y directly.
- Three consecutive sentences match length? Break one.
- Paragraph ends with punchy one-liner? Vary it.
- Em-dash anywhere? Remove it.
- Vague declarative ("The implications are significant")? Name the specific implication.
- Narrator-from-a-distance ("Nobody designed this")? Put the reader in the scene.
- Meta-joiners ("The rest of this essay...")? Delete. Let the essay move.
- Sentence over 25 words, or an instruction over 20? Split it.
- Two instructions in one sentence ("open X and then check Y")? One per sentence, or a numbered list for three or more.
- Semicolon? Split the sentence.
- Phrasal verb (spin up, reach out, look into, kick off, roll out)? Use the plain verb (start, contact, check, begin, deploy).
- Action frozen into a noun ("perform a review of", "provides support for")? Use the verb ("review", "supports").
- Present perfect ("has been failing", "we have added") where simple past says the same? Use the simple tense. Keep it only when the compound form carries meaning.
- Did a hedge get stronger ("may have" became "did", "sometimes" vanished)? Restore it. Confidence is content.
- Jargon where an everyday word works? Swap it.
- Unexplained acronym? Expand it on first use or cut it.
- Noun pile-up ("deployment pipeline configuration drift remediation")? Unstack it into a clause with a verb.
- Bold label with a colon at the start of a bullet? Make it a plain sentence.
- Heading over two sentences of text? Remove it.
- Curly quotes or apostrophes? Straighten them.
- "serves as", "boasts", "stands as", "acts as"? Use "is" or the real verb.
- Trailing "-ing" rider ("..., ensuring X", "..., highlighting Y")? Cut it or make it its own sentence.
- Closer or send-off ("In conclusion", "Stay tuned", "I hope this helps", "Let me know if")? Delete.
- Disclaimer about knowledge or ability ("As of my last update", "I can't verify")? Delete or state the actual uncertainty once.
- Re-explaining something the reader already knows or asked for? Cut it.
- "Experts agree" or "it is well known" with no source? Name the source or cut.
- American spelling (organize, color, license as a noun)? Make it British.
- Length: aim for about 80 words on an MR description, three sentences on a chat message, about 150 words per docs section and two sentences for a TL;DR. These are targets, not failures; go over only when the facts need it.
- Fact check: every name, number, command, path and qualifier matches the text you started with.
- Last: `python3 ~/.claude/skills/stop-slop/scripts/ste-lint.py FILE` on the finished text. Fix hard violations; treat synonym-rotation as advisory.

## Scoring

Rate 1-10 on each dimension:

| Dimension | Question |
|-----------|----------|
| Directness | Statements or announcements? |
| Rhythm | Varied or metronomic? |
| Trust | Respects reader intelligence? |
| Authenticity | Sounds human? |
| Density | Anything cuttable? |
| Simplicity | Could a colleague outside the team follow it? |
| Parseability | Could a non-native reader or an agent read it one way only? (STE100: sentence length, one instruction, no phrasal verbs, hedges intact) |

Below 49/70: revise.

## Examples

See [references/examples.md](references/examples.md) for before/after transformations.

## License

MIT
