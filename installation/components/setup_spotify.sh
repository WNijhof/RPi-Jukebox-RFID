#!/usr/bin/env bash
# Eigen uitbreiding muziekbox: Spotify Connect (Spotify Soloist) + koppeling met Spotify-account
#
# Usage:
#   ./setup_spotify.sh              install/update the Soloist speaker service
#   ./setup_spotify.sh soloist      same
#   ./setup_spotify.sh update       download a newer Soloist build if available (run daily by soloist-update.timer)
#   ./setup_spotify.sh auth         (re-)connect the Web API login from the command line
#
# Optional: DEVICE_NAME="Muziekbox" ./setup_spotify.sh
#
# Soloist is Spotify's official headless Spotify Connect client. It needs an API key from
# https://developer.spotify.com (Spotify Soloist API Key page), stored in ${KEY_FILE}.
# The key and the Spotify account are set up in the Web App: Settings -> Spotify.
# The builds need glibc >= 2.38. On older systems (Raspberry Pi OS Bookworm) a private copy
# of the Debian Trixie glibc is used for Soloist only; the rest of the system is untouched.
# Builds expire after 90 days, hence the daily update timer.

set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
DEVICE_NAME="${DEVICE_NAME:-Muziekbox}"
SOLOIST_DIR="${HOME}/.local/lib/soloist"
KEY_FILE="${HOME}/.config/soloist/soloist.env"
USER_SERVICE_DIR="${HOME}/.config/systemd/user"
SOLOIST_DOWNLOAD_URL="https://soloist-builds.spotifycdn.com/soloist_release_%ARCH%.tar.gz"
DEBIAN_GLIBC_URL="https://deb.debian.org/debian"
DEBIAN_GLIBC_SUITE="trixie"
GLIBC_REQUIRED="2.38"

soloist_arch() {
  case "$(uname -m)" in
    armv7l) echo "arm32" ;;
    aarch64) echo "arm64" ;;
    x86_64) echo "x86_64" ;;
    *) echo "ERROR: Soloist is not available for $(uname -m)" >&2; return 1 ;;
  esac
}

debian_arch() {
  case "$1" in
    arm32) echo "armhf" ;;
    arm64) echo "arm64" ;;
    x86_64) echo "amd64" ;;
  esac
}

needs_private_glibc() {
  local system_glibc
  system_glibc=$(ldd --version | head -n 1 | grep -oE '[0-9]+\.[0-9]+$')
  [[ "$(printf '%s\n%s\n' "${GLIBC_REQUIRED}" "${system_glibc}" | sort -V | head -n 1)" != "${GLIBC_REQUIRED}" ]]
}

install_private_glibc() {
  local arch deb_arch tmp_dir
  arch=$(soloist_arch)
  deb_arch=$(debian_arch "${arch}")
  echo "==> Glibc ${GLIBC_REQUIRED}+ uit Debian ${DEBIAN_GLIBC_SUITE} ophalen (alleen voor Soloist)"
  # Errors are returned explicitly: this runs inside a condition, where 'set -e' does not apply
  tmp_dir=$(mktemp -d) || return 1
  curl -sS --fail --retry 3 -o "${tmp_dir}/Packages.xz" \
      "${DEBIAN_GLIBC_URL}/dists/${DEBIAN_GLIBC_SUITE}/main/binary-${deb_arch}/Packages.xz" \
    && xz -d "${tmp_dir}/Packages.xz" \
    || { echo "ERROR: Debian package list download failed" >&2; rm -rf "${tmp_dir}"; return 1; }
  for pkg in libc6 libatomic1; do
    local deb_path
    deb_path=$(awk -v p="${pkg}" '/^Package: /{ok=($2==p)} ok && /^Filename: /{print $2; exit}' "${tmp_dir}/Packages")
    [[ -n "${deb_path}" ]] || { echo "ERROR: ${pkg} not found in Debian ${DEBIAN_GLIBC_SUITE}" >&2; rm -rf "${tmp_dir}"; return 1; }
    curl -sS --fail --retry 3 -o "${tmp_dir}/${pkg}.deb" "${DEBIAN_GLIBC_URL}/${deb_path}" \
      && dpkg-deb -x "${tmp_dir}/${pkg}.deb" "${tmp_dir}/root" \
      || { echo "ERROR: ${pkg} download failed" >&2; rm -rf "${tmp_dir}"; return 1; }
  done
  rm -rf "${SOLOIST_DIR}/glibc"
  mv "${tmp_dir}/root" "${SOLOIST_DIR}/glibc" || { rm -rf "${tmp_dir}"; return 1; }
  rm -rf "${tmp_dir}"
}

# Point the binary at the private glibc (interpreter + rpath). The PipeWire/PulseAudio client
# libraries Soloist loads at runtime still come from the system library directories.
link_private_glibc() {
  local binary="$1"
  needs_private_glibc || return 0
  [[ -d "${SOLOIST_DIR}/glibc" ]] || install_private_glibc || return 1
  command -v patchelf > /dev/null || sudo apt-get install -y patchelf || return 1
  local libc ld lib_dir loader
  libc=$(find "${SOLOIST_DIR}/glibc" -name 'libc.so.6' | head -n 1)
  ld=$(find "${SOLOIST_DIR}/glibc" -name 'ld-linux*.so.*' | head -n 1)
  [[ -n "${libc}" && -n "${ld}" ]] || { echo "ERROR: private glibc is incomplete" >&2; return 1; }
  lib_dir=$(dirname "${libc}")
  loader="${lib_dir}/$(basename "${ld}")"
  chmod u+w "${binary}" \
    && patchelf --set-interpreter "${loader}" --set-rpath "${lib_dir}" "${binary}"
}

DOWNLOAD_NEW=0
DOWNLOAD_UP_TO_DATE=1
DOWNLOAD_FAILED=2

# Downloads the Soloist build and installs it only if it is complete and runs.
# Returns DOWNLOAD_NEW, DOWNLOAD_UP_TO_DATE or DOWNLOAD_FAILED (the installed build is then untouched).
# Every step is checked explicitly: callers use this function in a condition, where 'set -e' does not apply.
# (On 2026-11-03 a download that broke off after 2 MiB was installed that way and Soloist crashed.)
download_soloist() {
  local arch url tmp_dir archive
  arch=$(soloist_arch) || return ${DOWNLOAD_FAILED}
  url="${SOLOIST_DOWNLOAD_URL/\%ARCH\%/${arch}}"
  mkdir -p "${SOLOIST_DIR}" || return ${DOWNLOAD_FAILED}
  tmp_dir=$(mktemp -d) || return ${DOWNLOAD_FAILED}
  archive="${tmp_dir}/soloist.tar.gz"
  local curl_args=(-sS --fail --location --retry 3 --retry-delay 30 --connect-timeout 30 --max-time 1800 -R -o "${archive}")
  # Only download if newer than the archive we have
  if [[ -f "${SOLOIST_DIR}/soloist.tar.gz" ]]; then
    curl_args+=(-z "${SOLOIST_DIR}/soloist.tar.gz")
  fi
  if ! curl "${curl_args[@]}" "${url}"; then
    echo "ERROR: Soloist download failed, keeping the installed build" >&2
    rm -rf "${tmp_dir}"
    return ${DOWNLOAD_FAILED}
  fi
  # Not modified: curl does not create the output file
  if [[ ! -s "${archive}" ]] || cmp -s "${archive}" "${SOLOIST_DIR}/soloist.tar.gz"; then
    rm -rf "${tmp_dir}"
    return ${DOWNLOAD_UP_TO_DATE}
  fi
  if ! gzip -t "${archive}" \
      || ! tar -xzf "${archive}" -C "${tmp_dir}" soloist \
      || [[ ! -x "${tmp_dir}/soloist" ]] \
      || ! link_private_glibc "${tmp_dir}/soloist" \
      || ! "${tmp_dir}/soloist" --version > /dev/null; then
    echo "ERROR: Downloaded Soloist build is incomplete or does not run, keeping the installed build" >&2
    rm -rf "${tmp_dir}"
    return ${DOWNLOAD_FAILED}
  fi
  # Keep the working build to fall back to if the new one does not stay up
  if [[ -x "${SOLOIST_DIR}/soloist" ]]; then
    cp -p "${SOLOIST_DIR}/soloist" "${SOLOIST_DIR}/soloist.vorige"
    [[ -f "${SOLOIST_DIR}/soloist.tar.gz" ]] && cp -p "${SOLOIST_DIR}/soloist.tar.gz" "${SOLOIST_DIR}/soloist.tar.gz.vorige"
  fi
  # Copy next to the target first, then rename: the switch itself cannot leave a half file behind
  if ! cp -p "${tmp_dir}/soloist" "${SOLOIST_DIR}/soloist.nieuw" \
      || ! mv -f "${SOLOIST_DIR}/soloist.nieuw" "${SOLOIST_DIR}/soloist" \
      || ! mv -f "${archive}" "${SOLOIST_DIR}/soloist.tar.gz"; then
    echo "ERROR: Installing the Soloist build failed" >&2
    rm -rf "${tmp_dir}" "${SOLOIST_DIR}/soloist.nieuw"
    restore_previous_soloist
    return ${DOWNLOAD_FAILED}
  fi
  rm -rf "${tmp_dir}"
  return ${DOWNLOAD_NEW}
}

restore_previous_soloist() {
  [[ -x "${SOLOIST_DIR}/soloist.vorige" ]] || return 1
  echo "==> Vorige Soloist-build terugzetten" >&2
  cp -p "${SOLOIST_DIR}/soloist.vorige" "${SOLOIST_DIR}/soloist.nieuw" \
    && mv -f "${SOLOIST_DIR}/soloist.nieuw" "${SOLOIST_DIR}/soloist" || return 1
  # Restore the matching archive too, so the next run downloads the new build again
  if [[ -f "${SOLOIST_DIR}/soloist.tar.gz.vorige" ]]; then
    cp -p "${SOLOIST_DIR}/soloist.tar.gz.vorige" "${SOLOIST_DIR}/soloist.tar.gz"
  fi
}

# True if soloist.service is still running some seconds after a restart
soloist_service_stays_up() {
  sleep 15
  systemctl --user is-active --quiet soloist.service
}

install_service() {
  local name="$1"
  sed -e "s|%%DEVICE_NAME%%|${DEVICE_NAME}|g" -e "s|%%SOLOIST_DIR%%|${SOLOIST_DIR}|g" \
    -e "s|%%PROJECT_ROOT%%|${PROJECT_ROOT}|g" \
    "${PROJECT_ROOT}/resources/default-services/${name}" > "${USER_SERVICE_DIR}/${name}"
}

install_soloist() {
  echo "==> Spotify Soloist installeren in ${SOLOIST_DIR}"
  local rc=0
  download_soloist || rc=$?
  if [[ ${rc} -eq ${DOWNLOAD_UP_TO_DATE} ]]; then
    echo "    Nieuwste versie staat er al"
  elif [[ ${rc} -eq ${DOWNLOAD_FAILED} ]]; then
    echo "ERROR: Soloist kon niet worden geinstalleerd"
    exit 1
  fi
  "${SOLOIST_DIR}/soloist" --version

  # The previous speaker (librespot) would show up as a second device with the same name
  if systemctl --user list-unit-files librespot.service > /dev/null 2>&1; then
    echo "==> Oude librespot-dienst uitzetten"
    systemctl --user disable --now librespot.service || true
    rm -f "${USER_SERVICE_DIR}/librespot.service"
  fi

  echo "==> User services soloist.service en soloist-update.timer aanmaken (naam: ${DEVICE_NAME})"
  mkdir -p "${USER_SERVICE_DIR}"
  install_service soloist.service
  install_service soloist-update.service
  install_service soloist-update.timer

  # Keep user services running without anybody logged in
  sudo loginctl enable-linger "$(whoami)"

  systemctl --user daemon-reload
  systemctl --user enable soloist.service soloist-update.timer
  systemctl --user start soloist-update.timer
  # Without a key Soloist cannot start yet: the key is entered in the Web App, which then starts it
  if [[ -s "${KEY_FILE}" ]]; then
    systemctl --user restart soloist.service
  fi
  echo
  echo "Koppel het Spotify-account op de webpagina van de box: Instellingen -> Spotify."
  echo
}

update_soloist() {
  local rc=0
  download_soloist || rc=$?
  case ${rc} in
    "${DOWNLOAD_UP_TO_DATE}")
      echo "==> Soloist is up-to-date" ;;
    "${DOWNLOAD_NEW}")
      echo "==> Nieuwe Soloist-build geinstalleerd: $("${SOLOIST_DIR}/soloist" --version)"
      # Without a key the speaker cannot run at all, so there is nothing to compare with
      [[ -s "${KEY_FILE}" ]] || return 0
      systemctl --user restart soloist.service
      if ! soloist_service_stays_up; then
        echo "ERROR: Nieuwe Soloist-build blijft niet draaien" >&2
        restore_previous_soloist && systemctl --user restart soloist.service
        exit 1
      fi ;;
    *)
      exit 1 ;;
  esac
}

connect_account() {
  echo "==> Spotify-account koppelen"
  cd "${PROJECT_ROOT}"
  # shellcheck disable=SC1091
  source .venv/bin/activate || { echo "ERROR: Failed to activate virtual environment for python"; exit 1; }
  cd src/jukebox
  python run_spotify_auth.py
}

case "${1:-all}" in
  soloist) install_soloist ;;
  update) update_soloist ;;
  auth) connect_account ;;
  all) install_soloist ;;
  *) echo "Usage: $0 [soloist|update|auth]"; exit 1 ;;
esac
