"""Record the fake partner's traffic as a contract: python scripts/record_contracts.py

Re-record only when a change to the contract is intended (for example a new major
version). An additive change should pass the existing recording unchanged.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # for "examples"

from examples.fake_partner import scenario  # noqa: E402
from partner_api_kit import contracts  # noqa: E402
from partner_api_kit.demo import PARTNER  # noqa: E402

OUT = Path("contracts/acme_scheduling.json")


def main() -> None:
    interactions: list[dict] = []
    scenario.run(
        hooks=[contracts.record_hook(interactions)],
        on_state=lambda name: interactions.append({"given": name}),
    )
    OUT.parent.mkdir(exist_ok=True)
    contracts.save(OUT, PARTNER, interactions)
    requests = sum("request" in i for i in interactions)
    print(f"recorded {requests} requests to {OUT}")


if __name__ == "__main__":
    main()
