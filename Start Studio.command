#!/bin/sh
cd "$(dirname "$0")" || exit 1
export PATH="/Library/Frameworks/Python.framework/Versions/3.13/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
for py in python3.13 python3.12 python3.11 python3; do
  if "$py" -c 'import sys; sys.exit(not ((3,11)<=sys.version_info[:2]<=(3,13)))' 2>/dev/null; then
    exec "$py" -B -X utf8 config/studio_app.py "$@"
  fi
done
echo '请先从 python.org 安装 Python 3.13，再双击 Start Studio.command。'
echo 'Install Python 3.13 from python.org, then reopen this launcher.'
