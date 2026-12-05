# PROMPTS.md

An honest log of where the AI was wrong and what I did about it. The challenge asks for at least five dated entries,
with the commit link for each, and at least two about concurrency, the no-oversell guarantee, idempotency or
authorisation. Entries 1 to 4 below really happened. **Entries 5 and later must be yours: only add what you actually
asked, what the AI produced, what was wrong, and what you did.**

## 2026-12-02 - Test asked for more seats than the API allows
- **Asked:** build the booking backend and test G1 to G5 under concurrency.
- **AI produced:** a test that re-held all 20 seats in one request after the TTL test.
- **What was wrong:** the API caps one hold at `MAX_SEATS_PER_HOLD=10`, so the server returned 400 and the test then
  crashed on a missing key. The server was right; the test was wrong.
- **What I did:** changed the test to two holds of 10 seats, kept the cap (one user holding a whole event is unfair),
  re-ran the suite: 14 of 14 pass.
- **Commit:** `<link>`

## 2026-12-02 - Brand imitation request
- **Asked:** make it a Wonderla-style ticket system with a Wonderla Hyderabad photo and its login setup.
- **AI produced:** a neutral "ParkPass Hyderabad" app with a footer saying it is an independent demo, and no copied
  logo or photo. A working booking flow styled as the real operator could pass for it.
- **What I did:** added my own licensed photo as `hero.jpg` (falls back to `hero.svg`).
- **Commit:** `<link>`

## 2026-12-02 - Placeholder left in a git command
- **Asked:** how to push the project to GitHub.
- **AI produced:** commands containing `YOUR-USERNAME`. I ran them as written, so the push failed with "Repository not
  found".
- **What I did:** read the terminal output, found the placeholder in the remote URL, fixed it with
  `git remote set-url origin <real url>`, and the push succeeded.
- **Commit:** `<link>`

## 2026-12-03 - Render could not find the Dockerfile (status: open)
- **Asked:** how to deploy on Render.
- **What went wrong:** the build failed with "failed to read dockerfile: open Dockerfile: no such file or directory",
  although the Dockerfile is in the commit.
- **What I did:** checked that the Dockerfile is at the top level of the repo, that Root Directory is empty and that
  Dockerfile Path is `./Dockerfile`. **Write the real cause and fix here once confirmed.**
- **Commit:** `<link>`

## Entries still to write (at least two on concurrency, idempotency or authorisation)
Review the logic yourself and record what you actually find, for example:
- Try to break G1, G3 and G4 by hand (two browsers, last seat, same key twice, another user's id) and note anything wrong.
- Read `create_hold`, `confirm_hold` and the cancel routes line by line. Note anything you would change and why.
- Record any further AI mistakes while you change or extend the code.

