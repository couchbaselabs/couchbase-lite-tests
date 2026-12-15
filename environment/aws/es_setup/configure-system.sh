#!/bin/bash

set -x

mkdir -p $HOME/audit
mkdir -p $HOME/cert
mkdir -p $HOME/database
mkdir -p $HOME/log
mkdir -p $HOME/shell2http
mkdir -p $HOME/user

sudo dnf install -y wget
# gdb lets collect-logs.sh record where each Edge Server thread is blocked
sudo dnf install -y gdb

curl -LO https://github.com/caddyserver/caddy/releases/download/v2.10.2/caddy_2.10.2_linux_amd64.tar.gz
tar xvf caddy_2.10.2_linux_amd64.tar.gz caddy
rm caddy_2.10.2_linux_amd64.tar.gz

pushd $HOME/shell2http
curl -LO https://github.com/msoap/shell2http/releases/download/v1.17.0/shell2http_1.17.0_linux_amd64.tar.gz
tar xvf shell2http_1.17.0_linux_amd64.tar.gz shell2http
rm shell2http_1.17.0_linux_amd64.tar.gz

if ! command -v iptables &>/dev/null; then
  sudo dnf install iptables-services -y
  sudo systemctl enable iptables
  sudo systemctl start iptables
fi
if ! command -v unzip >/dev/null 2>&1; then
  sudo dnf install unzip -y
fi
sudo iptables -F
