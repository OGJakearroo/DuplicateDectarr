"""Docker health check: does the app answer, and is its job thread alive?

A NAS that is down doesn't count as unhealthy: a restart wouldn't help, and the app says so itself.
"""
import os
import sys
import urllib.request

try:
    direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))      # never through HTTP_PROXY
    with direct.open(f"http://127.0.0.1:{os.environ.get('PORT') or 8585}/ping", timeout=8) as r:
        sys.exit(0 if r.status == 200 else 1)
except OSError as e:
    sys.exit(f"No answer: {e}")
