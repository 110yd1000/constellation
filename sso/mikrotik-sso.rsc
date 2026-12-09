# Router: local DNS for the single sign-on names (step 1). Template: sso/render.sh fills it in.
# Paste into the router terminal, or upload and run: /import mikrotik-sso.rsc
# Every name points at Caddy in LXC 101, which serves them with the trusted *.@DOMAIN@
# certificate. Phones never need the internet to find them. Safe to run again.
:local proxy "@PROXY_ADDRESS@"
:foreach h in={@HOST_LIST@} do={
    :local n ($h . ".@DOMAIN@")
    /ip dns static remove [find where name=$n and comment="media sso"]
    /ip dns static add name=$n address=$proxy comment="media sso"
}
:put "media sso: names under @DOMAIN@ now point at $proxy"
