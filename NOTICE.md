# NOTICE: data, vendors and third-party terms

- This repository contains NO market data. Research that used licensed futures data is described; the bars came from a licensed futures data vendor (licensed data, not included in this repository, not redistributable), and that data is licensed and is NOT included.
  Every test and demo here uses synthetic data generated in code.
- Names of brokers, exchanges or data vendors that appear in code or comments are descriptive only. No affiliation or endorsement is implied.
- The broker adapter is exercised only against a fake in-process transport. No real broker library is installed or imported by the tests, and
  no broker behaviour in this repository has been verified against a live service.
- Contract specifications and margin numbers in the code are illustrative placeholders for tests, not authoritative quotes.
- The shipped fee profile `config/fee_profiles/example_fee_profile.toml` is an OBVIOUSLY FAKE example (broker = "EXAMPLE_ONLY", invented numbers, status UNVERIFIED_PLACEHOLDER).
  It exists only because the fee-policy tests read a profile file; it is not any broker's fee or margin schedule. Enter and verify your own figures before any real use.
- Prop-firm and exchange rules are not reproduced here. Anything in the code that resembles such a rule is a generic, configurable parameter.
- Do not commit credentials, webhook URLs or market data to a fork of this repository.
