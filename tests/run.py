"""Skeleton only: replace with your own seeded workload generator and G1-G4 checkers (handout §7.2).
Contract: env BASE_URL, SEED, ADMIN_TOKEN; finish within 5 minutes; the LAST stdout line is JSON like below;
exit code 0 = all passed, 1 = at least one guarantee failed. Reporting failures that are not real costs points
(false alarms on the reference, or failures outside what a bug can explain), so only report what you observed."""
import json, os, sys
violations = {"G1": 0, "G2": 0, "G3": 0, "G4": 0}
# ... your workload and checkers go here ...
print(json.dumps({g: {"passed": v == 0, "violations": v} for g, v in violations.items()}))
sys.exit(0 if all(v == 0 for v in violations.values()) else 1)
