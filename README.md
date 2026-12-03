# Mini Social — your repository

Quick start
    export ADMIN_TOKEN=dev
    pip install httpx pyyaml               # once: public suite (httpx), check_repo (pyyaml)
    make up                                # docker compose up -d --build --scale app=3
    python tools/check_repo.py --docker    # compose rules, repo layout, multi-arch images, and the grader's safety check
    BASE_URL=http://localhost:8080 ADMIN_TOKEN=dev python public_suite/run.py

Design report (fixed format): fill in docs/design.json (see the example inside), add docs/design.pdf (1-2 page architecture diagram),
then run `python tools/check_design.py .` until it reports no problems. It uses the same checks as the TA.
Tests you write live in tests/ (see tests/README.md; tests/run.py shows the output contract). Mark the first working version with
`git tag baseline` and the version you submit with `git tag final`. Commit often; the submission records the baseline and final commit SHAs.

Repo layout to keep (handout §9): Makefile (up / down / chaos — add your own chaos target), tests/, docs/design.json, docs/design.pdf,
docs/ai_log.md, docs/cloud.md (cloud bonus only), results/loadtest.json and results/baseline_loadtest.json (from the perf tool).

Submitting (handout §9):
- by 12/8: upload your repo URL to NTU COOL. Use a private GitHub repo and invite the TA's GitHub account (announced on COOL) as collaborator.
- at code freeze (12/13 23:59): push the `baseline` and `final` tags, then upload to NTU COOL
  (1) SUBMISSION.txt (copy SUBMISSION.example.txt; repo URL + baseline/final commit SHAs; do not commit it),
  (2) final.zip made with `git archive --format=zip -o final.zip final`, (3) its SHA-256 (`shasum -a 256 final.zip`).
  Everything else (report, results/, tests/) is graded from the final commit in your repo.

The grader refuses to start a stack that can reach the host (privileged, host network/pid, cap_add, devices, docker.sock,
bind mounts or env_file from outside the repo, build ssh/secrets). `check_repo.py --docker` runs the same check;
remember that docker compose also merges docker-compose.override.yml automatically.

Performance measurement (released 12/1, tentative): the perf tool arrives as a separate drop in perf/; see its README.
