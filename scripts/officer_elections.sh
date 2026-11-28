#!/bin/sh
# Create the December officer election polls (Bylaws Article III).
#
# Run on the droplet, from anywhere, once a year before Dec 1:
#
#     sh scripts/officer_elections.sh you@example.com          # this year
#     sh scripts/officer_elections.sh you@example.com 2027     # a specific year
#
# Shows a dry run (every poll, its dates, and the candidate list), asks you to
# type "yes", then creates the polls. Candidates are members with dues paid
# through Dec 31 of the given year; the polls elect officers for the next year.
# Re-running is safe: polls that already exist are skipped.
#
# Plain POSIX sh on purpose, so `sh` and `bash` both work.

set -eu

cd "$(dirname "$0")/.."

EMAIL="${1:-}"
YEAR="${2:-$(date +%Y)}"
COMPOSE="${COMPOSE:-docker compose -f docker-compose.prod.yml}"

if [ -z "$EMAIL" ]; then
    echo "usage: sh scripts/officer_elections.sh <admin-email> [year]" >&2
    exit 1
fi

run_poll_script() {
    # $COMPOSE is intentionally unquoted: it is a command plus its arguments.
    $COMPOSE exec -T web python -m scripts.create_officer_election_polls \
        --year "$YEAR" --created-by-email "$EMAIL" "$@"
}

echo "== Dry run: officer election polls for the $((YEAR + 1)) term =="
run_poll_script

echo ""
printf 'Create these polls on the live site? Type yes to continue: '
read -r answer
if [ "$answer" != "yes" ]; then
    echo "Nothing created."
    exit 0
fi

run_poll_script --commit
echo "Done. Check the polls page on the site."
