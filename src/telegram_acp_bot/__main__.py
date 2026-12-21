"""Entry-point module, in case you use `python -m telegram_acp_bot`."""

import sys

from telegram_acp_bot import main

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
