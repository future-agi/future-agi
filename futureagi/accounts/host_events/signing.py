"""Constants of the Future AGI -> Omega EE host-events channel. No Django dependency.

The channel's shared secret also signs Omega EE's trigger admission requests
(``accounts.views.omega_trigger_admission``).
"""

import re

# The shortest shared secret either side accepts.
MIN_SECRET_BYTES = 32
# Which of EE's secrets a request names, so the secret can be rotated.
KEY_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z", re.ASCII)
