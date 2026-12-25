#!/bin/sh
# Builds the image and runs pytest in it. Arguments go to pytest.
set -eu
cd "$(dirname "$0")"
docker build --quiet --tag time-machine-reader-test . >/dev/null
exec docker run --rm --network none --device /dev/fuse --cap-add SYS_ADMIN --security-opt apparmor=unconfined \
    --volume "$PWD":/repo:ro --workdir /repo --entrypoint python3 time-machine-reader-test \
    -m pytest -p no:cacheprovider "$@"
