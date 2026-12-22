#!/usr/bin/env bash
# 從 iWave_bladeRF2_rx_FPGA 的 git 建置各發行版本的 libbladeRF 與 Python binding，放在 libbladeRF/v<版本>，
# 網頁「總覽」的「改用其他 libbladeRF」會列出來。不會更動系統安裝的檔案，也不會更動那個 repo 的工作目錄。
#   tools/build_libraries.sh [版本...]     沒給版本就建置全部；已建置而且來源沒變的會跳過
#   tools/build_libraries.sh --list        只列出可以建置的「版本 commit」
# IWAVE_REPO 指定 repo 位置（預設是旁邊的 iWave_bladeRF2_rx_FPGA）。需要 docker。
set -uo pipefail
HERE=$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)
REPO=$(readlink -f "${IWAVE_REPO:-$HERE/../iWave_bladeRF2_rx_FPGA}")
OUT=$HERE/libbladeRF
IMAGE=iwave-rx-dev

die() { echo "✘ $*" >&2; exit 1; }
git -C "$REPO" rev-parse --git-dir >/dev/null 2>&1 || die "找不到 git repo：$REPO（以 IWAVE_REPO 指定）"

# 每行「版本 commit」，舊版在前。取把 VERSION 改成該版本的 commit，不用標籤：v1.1.0、v1.2.0 沒有標籤，
# v1.3.0 的標籤打在後面的開發版上，已含部分 v1.4.0 的功能
releases() {
    local commit
    for commit in $(git -C "$REPO" log --all --format=%H -- VERSION); do
        echo "$(git -C "$REPO" show "$commit:VERSION" 2>/dev/null | tr -d '[:space:]') $commit"
    done | grep -E '^[0-9]+\.[0-9]+\.[0-9]+ ' | awk '!seen[$1]++' | sort -V
}

build() {
    local version=$1 commit
    commit=$(awk -v v="$version" '$1 == v { print $2 }' <<< "$RELEASES")
    [ -n "$commit" ] || { echo "✘ $REPO 沒有 v$version；可用：$(cut -d' ' -f1 <<< "$RELEASES" | xargs)" >&2; return 1; }
    if [ "$(cat "$OUT/v$version/COMMIT" 2>/dev/null)" = "$commit" ]; then
        echo "v$version 已建置（${commit::7}）"
        return
    fi
    echo "建置 v$version（${commit::7}）…"
    local work=$OUT/.build-v$version
    rm -rf "$work"
    mkdir -p "$work"
    git -C "$REPO" archive "$commit" VERSION fpga/build_host.sh bladeRF | tar -x -C "$work" || return 1
    docker run --rm -u "$(id -u):$(id -g)" -e HOME=/tmp -v "$work":/work -w /work "$IMAGE" bash fpga/build_host.sh \
        || { echo "✘ v$version 建置失敗，紀錄在 $work/.build" >&2; return 1; }
    echo "$commit" > "$work/.build/host-install/COMMIT"
    # 先建好再換上，失敗時原本的那一份還在
    rm -rf "$OUT/v$version"
    mv "$work/.build/host-install" "$OUT/v$version"
    rm -rf "$work"
}

RELEASES=$(releases)
[ -n "$RELEASES" ] || die "$REPO 沒有任何發行版本"
[ "${1:-}" != --list ] || { echo "$RELEASES"; exit 0; }
command -v docker >/dev/null || die "找不到 docker"
docker image inspect "$IMAGE" >/dev/null 2>&1 || docker build -t "$IMAGE" "$REPO/docker" || die "無法建置開發映像 $IMAGE"

[ $# -gt 0 ] || set -- $(cut -d' ' -f1 <<< "$RELEASES")
failed=()
for version in "$@"; do
    build "${version#v}" || failed+=("$version")
done
[ ${#failed[@]} = 0 ] || die "沒有完成：${failed[*]}"
echo "完成，放在 $OUT"
