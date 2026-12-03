Your own black-box tests (handout §7.2): a container (tests/Dockerfile) that only uses the public API at BASE_URL,
with a seeded workload generator and G1-G4 checkers. `run.py` is a skeleton showing the output contract.
`make test` runs it against your stack. The TA also runs it against a reference and hidden buggy implementations (M1).
