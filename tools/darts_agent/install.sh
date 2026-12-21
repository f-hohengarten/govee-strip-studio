#!/bin/sh
# Installs the darts agent as a systemd user service of the current user.
# Run on the darts computer (Autodarts + darts-caller), from this folder:  sh install.sh
set -eu
here=$(cd "$(dirname "$0")" && pwd)
mkdir -p ~/.local/share/darts-agent ~/.config/darts-agent ~/.config/systemd/user
install -m 0755 "$here/darts_agent.py" ~/.local/share/darts-agent/darts_agent.py
install -m 0644 "$here/darts-agent.service" ~/.config/systemd/user/darts-agent.service
if [ ! -s ~/.config/darts-agent/token ]; then
  (umask 077; python3 -c 'import secrets; print(secrets.token_urlsafe(24))' > ~/.config/darts-agent/token)
fi
systemctl --user daemon-reload
systemctl --user enable --now darts-agent.service
systemctl --user restart darts-agent.service
echo "darts agent runs on port 8091."
echo "Token for Home Assistant (Darts > Einstellungen > System):"
cat ~/.config/darts-agent/token
if [ ! -f /etc/polkit-1/rules.d/50-darts-agent.rules ]; then
  echo
  echo "To allow restarting darts-caller (system service), run once:"
  echo "  sed 's/DARTS_USER/$(id -un)/' '$here/50-darts-agent.rules' | sudo tee /etc/polkit-1/rules.d/50-darts-agent.rules"
fi
