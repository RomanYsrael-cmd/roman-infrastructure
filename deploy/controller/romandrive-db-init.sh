#!/bin/sh
set -eu
umask 077

app_password_file=/run/secrets/romandrive_app_db_password
backup_password_file=/run/secrets/romandrive_backup_db_password
for password_file in "$app_password_file" "$backup_password_file"; do
	if [ ! -f "$password_file" ] || [ -L "$password_file" ] || [ ! -r "$password_file" ]; then
		printf '%s\n' 'A RomanDrive database role password is unavailable.' >&2
		exit 1
	fi
done
app_password=$(cat "$app_password_file")
backup_password=$(cat "$backup_password_file")
case "$app_password" in
	''|*[!a-f0-9]*)
		printf '%s\n' 'A RomanDrive database role password has an invalid format.' >&2
		exit 1
		;;
esac
case "$backup_password" in
	''|*[!a-f0-9]*)
		printf '%s\n' 'A RomanDrive database role password has an invalid format.' >&2
		exit 1
		;;
esac
if [ "${#app_password}" -ne 64 ] || [ "${#backup_password}" -ne 64 ]; then
	printf '%s\n' 'A RomanDrive database role password has an invalid length.' >&2
	exit 1
fi
sql_file=$(mktemp /tmp/romandrive-create-roles.XXXXXX)
schema_sql_file=$(mktemp /tmp/romandrive-grant-backup.XXXXXX)
cleanup_role_sql() {
	rm -f -- "$sql_file"
	rm -f -- "$schema_sql_file"
	unset app_password backup_password
}
trap cleanup_role_sql EXIT
trap 'exit 1' HUP INT TERM

cat > "$sql_file" <<SQL
CREATE ROLE romandrive_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION PASSWORD '$app_password';
CREATE ROLE romandrive_backup LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION PASSWORD '$backup_password';
ALTER DATABASE romandrive OWNER TO romandrive_app;
GRANT CONNECT ON DATABASE romandrive TO romandrive_backup;
SQL
if ! psql --username "$POSTGRES_USER" --dbname postgres --no-password \
	--set=ON_ERROR_STOP=1 --file "$sql_file" >/dev/null 2>&1; then
	printf '%s\n' 'RomanDrive database role initialization failed.' >&2
	exit 1
fi
cat > "$schema_sql_file" <<'SQL'
GRANT USAGE ON SCHEMA public TO romandrive_backup;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO romandrive_backup;
GRANT SELECT ON ALL SEQUENCES IN SCHEMA public TO romandrive_backup;
ALTER DEFAULT PRIVILEGES FOR ROLE romandrive_app IN SCHEMA public GRANT SELECT ON TABLES TO romandrive_backup;
ALTER DEFAULT PRIVILEGES FOR ROLE romandrive_app IN SCHEMA public GRANT SELECT ON SEQUENCES TO romandrive_backup;
SQL
if ! psql --username "$POSTGRES_USER" --dbname romandrive --no-password \
	--set=ON_ERROR_STOP=1 --file "$schema_sql_file" >/dev/null 2>&1; then
	printf '%s\n' 'RomanDrive read-only backup permissions could not be initialized.' >&2
	exit 1
fi
cleanup_role_sql
trap - EXIT HUP INT TERM
