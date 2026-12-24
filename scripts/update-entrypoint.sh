#!/bin/sh
set -eu

# A pending update survives the game's exit. Take the snapshot before the
# original entrypoint can run DepotDownloader or launch another game process.
if [ -s /update-state/pending ]; then
    IFS= read -r update_id < /update-state/pending
    case "$update_id" in
        ''|*[!0-9a-f]*) echo "Invalid update request ID." >&2; exit 1 ;;
    esac
    if [ "${#update_id}" -ne 32 ]; then
        echo "Invalid update request ID." >&2
        exit 1
    fi

    backup="/world-backups/pre-update-$update_id.tar.gz"
    if [ ! -f "$backup" ]; then
        (
            umask 077
            tar -czf "$backup.partial" -C /home/steam/server-files/WS Saved
            mv -f "$backup.partial" "$backup"
        )
        echo "Saved pre-update world backup to $backup."
    fi
fi

exec /home/steam/server/init.sh
