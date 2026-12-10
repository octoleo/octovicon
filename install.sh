#!/usr/bin/env bash
set -Eeuo pipefail

APP_NAME="Conky Victron Dashboard"
UNIT_NAME="victron-conky-data.service"
CONFIG_DIR="${HOME}/.config/victron"
CACHE_DIR="${HOME}/.cache/victron"
SYSTEMD_USER_DIR="${HOME}/.config/systemd/user"
RUNTIME_SCRIPT="${CONFIG_DIR}/conky.py"
ENV_FILE="${CONFIG_DIR}/victron.env"
UNIT_FILE="${SYSTEMD_USER_DIR}/${UNIT_NAME}"

SCRIPT_PATH="$(readlink -f "${BASH_SOURCE[0]}")"
SCRIPT_DIR="$(cd "$(dirname "${SCRIPT_PATH}")" && pwd)"
PWD_DIR="$(pwd)"

usage() {
	cat <<USAGE
${APP_NAME} installer and service manager

Usage:
  ./install.sh install --host <gx-host> [--enable]
  ./install.sh configure --host <gx-host>
  ./install.sh status
  ./install.sh start|stop|restart|enable|disable|logs
  ./install.sh run
  ./install.sh uninstall
  ./install.sh purge
  ./install.sh check

Actions:
  install      Copy src/conky.py into ~/.config/victron/, write the user
               systemd service, write the GX host config, and reload user
               systemd. This does not start the service.
  configure   Update only ~/.config/victron/victron.env with a new GX host.
  status      Show installed files, dependency state, output files, and the
               user service status.
  run         Run the installed script in the foreground. Use this once to
               authenticate and create auth.json before starting the service.
  uninstall   Stop/disable/remove the user service and installed runtime files.
               Keeps ~/.cache/victron so auth.json/status outputs survive.
  purge       Uninstall, then remove ~/.config/victron and ~/.cache/victron.
  check       Check local dependencies and user systemd access.

Host format:
  Use only the GX IP address or hostname, for example:
    192.168.30.5
    cerbo.local
    gx.example.internal

USAGE
}

note() {
	printf '%s\n' "$*"
}

warn() {
	printf 'Warning: %s\n' "$*" >&2
}

fail() {
	printf 'Error: %s\n' "$*" >&2
	exit 1
}

user_systemctl() {
	systemctl --user "$@"
}

try_user_systemctl() {
	if ! systemctl --user "$@"; then
		warn "systemctl --user $* failed. If you are installing over SSH, the user systemd bus may not be available."
		warn "Log into the desktop user session, or enable lingering with: sudo loginctl enable-linger ${USER}"
		return 1
	fi
}

normalize_host() {
	local host="$1"
	host="${host#http://}"
	host="${host#https://}"
	host="${host%%/*}"
	host="${host%/}"
	printf '%s' "${host}"
}

validate_host() {
	local host="$1"
	[[ -n "${host}" ]] || fail "GX host cannot be empty."
	[[ ! "${host}" =~ [[:space:]] ]] || fail "GX host must not contain spaces."
	[[ "${host}" != *":"* ]] || fail "GX host must not include a port. Use only the IP/hostname; the script uses HTTPS/WSS port 443."
	[[ "${host}" != *"/"* ]] || fail "GX host must not include a path."
}

read_current_host() {
	if [[ -f "${ENV_FILE}" ]]; then
		grep -E '^VICTRON_HOST=' "${ENV_FILE}" | tail -n 1 | cut -d= -f2- || true
	fi
}

prompt_host() {
	local current_host="${1:-}"
	local prompt="GX host/IP"
	local entered=""

	if [[ -n "${current_host}" ]]; then
		read -r -p "${prompt} [${current_host}]: " entered
		entered="${entered:-${current_host}}"
	else
		read -r -p "${prompt}: " entered
	fi

	entered="$(normalize_host "${entered}")"
	validate_host "${entered}"
	printf '%s' "${entered}"
}

parse_host_arg() {
	local host=""
	while [[ $# -gt 0 ]]; do
		case "$1" in
			--host|-h)
				shift
				[[ $# -gt 0 ]] || fail "--host requires a value."
				host="$1"
				;;
		esac
		shift || true
	done

	if [[ -n "${host}" ]]; then
		host="$(normalize_host "${host}")"
		validate_host "${host}"
		printf '%s' "${host}"
		return 0
	fi

	return 1
}

has_flag() {
	local wanted="$1"
	shift
	for arg in "$@"; do
		[[ "${arg}" == "${wanted}" ]] && return 0
	done
	return 1
}

find_source_script() {
	local candidates=(
		"${SCRIPT_DIR}/src/conky.py"
		"${SCRIPT_DIR}/source/conky.py"
		"${SCRIPT_DIR}/conky.py"
		"${PWD_DIR}/src/conky.py"
		"${PWD_DIR}/source/conky.py"
		"${PWD_DIR}/conky.py"
	)

	local candidate
	for candidate in "${candidates[@]}"; do
		if [[ -f "${candidate}" ]]; then
			printf '%s' "${candidate}"
			return 0
		fi
	done

	fail "Could not find conky.py. Expected src/conky.py, source/conky.py, or conky.py next to install.sh."
}

write_env_file() {
	local host="$1"
	mkdir -p "${CONFIG_DIR}"
	chmod 700 "${CONFIG_DIR}" || true
	cat > "${ENV_FILE}" <<ENV
# Written by install.sh for ${APP_NAME}.
# Use ./install.sh configure --host <gx-host> to update this value.
VICTRON_HOST=${host}
ENV
	chmod 600 "${ENV_FILE}" || true
}

write_service_file() {
	mkdir -p "${SYSTEMD_USER_DIR}"
	cat > "${UNIT_FILE}" <<'SERVICE'
[Unit]
Description=Conky Victron WebSocket data writer for Conky
Documentation=man:systemd.service(5)
After=network-online.target
Wants=network-online.target

[Service]
Type=exec
EnvironmentFile=%h/.config/victron/victron.env
Environment=PYTHONUNBUFFERED=1
WorkingDirectory=%h/.config/victron
# Remove old dashboard outputs so consumers do not render stale values after restart.
# auth.json, state.json, and optional raw.json are deliberately left intact.
ExecStartPre=/usr/bin/mkdir -p %h/.cache/victron
ExecStartPre=/usr/bin/rm -f %h/.cache/victron/conky.txt %h/.cache/victron/status.json
ExecStart=/usr/bin/python3 %h/.config/victron/conky.py --host ${VICTRON_HOST} --cache-dir %h/.cache/victron --output %h/.cache/victron/status.json --text-output %h/.cache/victron/conky.txt
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
SERVICE
	chmod 644 "${UNIT_FILE}" || true
}

install_runtime() {
	local source_script
	source_script="$(find_source_script)"
	mkdir -p "${CONFIG_DIR}" "${CACHE_DIR}"
	chmod 700 "${CONFIG_DIR}" "${CACHE_DIR}" || true
	install -m 0755 "${source_script}" "${RUNTIME_SCRIPT}"
}

check_dependencies() {
	local ok=1

	if command -v python3 >/dev/null 2>&1; then
		note "python3: $(command -v python3)"
	else
		warn "python3 was not found."
		ok=0
	fi

	if python3 - <<'PY' >/dev/null 2>&1
import paho.mqtt.client
PY
	then
		note "python module paho.mqtt: installed"
	else
		warn "python module paho.mqtt is missing. Install it with: sudo apt install -y python3-paho-mqtt"
		ok=0
	fi

	if command -v systemctl >/dev/null 2>&1; then
		note "systemctl: $(command -v systemctl)"
	else
		warn "systemctl was not found."
		ok=0
	fi

	if systemctl --user show-environment >/dev/null 2>&1; then
		note "systemd --user: available"
	else
		warn "systemd --user is not currently reachable."
		warn "Over SSH this may require: sudo loginctl enable-linger ${USER}"
		ok=0
	fi

	return $((1 - ok))
}

action_install() {
	local host=""
	local current_host=""
	local enable_service=0

	if host="$(parse_host_arg "$@")"; then
		:
	else
		current_host="$(read_current_host)"
		host="$(prompt_host "${current_host}")"
	fi

	if has_flag "--enable" "$@"; then
		enable_service=1
	fi

	install_runtime
	write_env_file "${host}"
	write_service_file
	try_user_systemctl daemon-reload || true

	if [[ "${enable_service}" -eq 1 ]]; then
		try_user_systemctl enable "${UNIT_NAME}" || true
	fi

	note "Installed ${APP_NAME}."
	note "Runtime script: ${RUNTIME_SCRIPT}"
	note "Host config:    ${ENV_FILE}"
	note "User service:   ${UNIT_FILE}"
	note "Cache/output:   ${CACHE_DIR}"
	note ""
	note "The service was not started."
	note "Next recommended step: ./install.sh run"
	note "After authentication succeeds, start it with: ./install.sh start"
}

action_configure() {
	local host=""
	if host="$(parse_host_arg "$@")"; then
		:
	else
		host="$(prompt_host "$(read_current_host)")"
	fi
	write_env_file "${host}"
	try_user_systemctl daemon-reload || true
	note "Updated GX host to: ${host}"
	note "Restart the service when ready: ./install.sh restart"
}

action_status() {
	note "${APP_NAME} status"
	note "Runtime script: ${RUNTIME_SCRIPT} $([[ -f "${RUNTIME_SCRIPT}" ]] && printf '(installed)' || printf '(missing)')"
	note "Host config:    ${ENV_FILE} $([[ -f "${ENV_FILE}" ]] && printf '(installed)' || printf '(missing)')"
	if [[ -f "${ENV_FILE}" ]]; then
		note "GX host:        $(read_current_host)"
	fi
	note "User service:   ${UNIT_FILE} $([[ -f "${UNIT_FILE}" ]] && printf '(installed)' || printf '(missing)')"
	note "Cache/output:   ${CACHE_DIR}"

	for file in "${CACHE_DIR}/status.json" "${CACHE_DIR}/conky.txt" "${CACHE_DIR}/raw.json" "${CACHE_DIR}/auth.json" "${CACHE_DIR}/state.json"; do
		if [[ -e "${file}" ]]; then
			note "Output/state:   ${file} ($(du -h "${file}" | awk '{print $1}'))"
		fi
	done

	note ""
	check_dependencies || true
	note ""
	if [[ -f "${UNIT_FILE}" ]]; then
		user_systemctl status "${UNIT_NAME}" --no-pager || true
	else
		warn "Service is not installed."
	fi
}

action_run() {
	[[ -x "${RUNTIME_SCRIPT}" ]] || fail "Runtime script is not installed. Run: ./install.sh install --host <gx-host>"
	local host
	host="$(read_current_host)"
	[[ -n "${host}" ]] || fail "GX host is not configured. Run: ./install.sh configure --host <gx-host>"
	note "Running foreground monitor. Use Ctrl+C after it authenticates and writes data."
	exec /usr/bin/python3 "${RUNTIME_SCRIPT}" \
		--host "${host}" \
		--cache-dir "${CACHE_DIR}" \
		--output "${CACHE_DIR}/status.json" \
		--text-output "${CACHE_DIR}/conky.txt"
}

action_logs() {
	journalctl --user -u "${UNIT_NAME}" -f
}

action_uninstall() {
	if [[ -f "${UNIT_FILE}" ]]; then
		try_user_systemctl stop "${UNIT_NAME}" || true
		try_user_systemctl disable "${UNIT_NAME}" || true
		rm -f "${UNIT_FILE}"
		try_user_systemctl daemon-reload || true
		try_user_systemctl reset-failed "${UNIT_NAME}" || true
	fi

	rm -f "${RUNTIME_SCRIPT}" "${ENV_FILE}"
	rmdir "${CONFIG_DIR}" 2>/dev/null || true
	note "Uninstalled ${APP_NAME}."
	note "Kept cache/output directory: ${CACHE_DIR}"
}

action_purge() {
	action_uninstall
	rm -rf "${CONFIG_DIR}" "${CACHE_DIR}"
	note "Purged ${CONFIG_DIR} and ${CACHE_DIR}."
}

main() {
	local action="${1:-}"
	if [[ -z "${action}" || "${action}" == "--help" || "${action}" == "-h" ]]; then
		usage
		exit 0
	fi
	shift || true

	case "${action}" in
		install) action_install "$@" ;;
		configure) action_configure "$@" ;;
		status) action_status ;;
		check) check_dependencies ;;
		run) action_run ;;
		logs) action_logs ;;
		start) user_systemctl start "${UNIT_NAME}" ;;
		stop) user_systemctl stop "${UNIT_NAME}" ;;
		restart) user_systemctl restart "${UNIT_NAME}" ;;
		enable) user_systemctl enable "${UNIT_NAME}" ;;
		disable) user_systemctl disable "${UNIT_NAME}" ;;
		uninstall) action_uninstall ;;
		purge) action_purge ;;
		*) usage; fail "Unknown action: ${action}" ;;
	esac
}

main "$@"
