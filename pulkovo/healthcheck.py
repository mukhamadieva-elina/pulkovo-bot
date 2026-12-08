"""Container readiness check without exposing diagnostics or credentials."""
import sys
import urllib.request


def main():
    if sys.argv[1:] != ['admin']:
        raise SystemExit(2)
    try:
        with urllib.request.urlopen('http://127.0.0.1:8080/healthz',timeout=5) as response:
            if response.status != 200:
                raise SystemExit(1)
    except Exception:
        raise SystemExit(1) from None


if __name__ == '__main__':
    main()
