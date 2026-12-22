"""Process exit codes: the contract between a bot process and its launcher (neutral version of the original package marker module)."""

EXIT_OK = 0
EXIT_CRASH = 1
EXIT_CONFIG = 2
EXIT_KILLED = 10
EXIT_RULE_HALT = 11
EXIT_STARTUP = 12
EXIT_FLATTEN_FAILED = 13
EXIT_SAFETY = 14
EXIT_PLANNED_RESTART = 20
#: exits that need a human: the launcher never restarts them and a halt marker blocks a manual restart until it is cleared
HUMAN_EXITS = (EXIT_CONFIG, EXIT_KILLED, EXIT_RULE_HALT, EXIT_STARTUP, EXIT_FLATTEN_FAILED, EXIT_SAFETY)
EXIT_NAMES = {EXIT_OK: "clean stop", EXIT_CRASH: "crash", EXIT_CONFIG: "configuration error", EXIT_KILLED: "kill switch",
              EXIT_RULE_HALT: "rule breach / guard halt", EXIT_STARTUP: "start-up check or reconciliation failed",
              EXIT_FLATTEN_FAILED: "unverified flatten (retries exhausted)", EXIT_SAFETY: "safety stop (clock / token)",
              EXIT_PLANNED_RESTART: "planned daily restart"}
