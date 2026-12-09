# Template: install.sh writes the filled-in copy to /etc/portal/generated/mikrotik-hotspot.rsc
# MikroTik ltAP LTE6 (RouterOS 7): Hotspot settings the portal needs. Review the variables, then
# upload this file to the router (Files) and run:  /import file-name=mikrotik-hotspot.rsc
# (Pasting it into the terminal line by line does not work: the variables below would be lost.)
# Safe to import again after changing portal.env: every item is updated or replaced, and the
# RADIUS secret and router API password you set are kept.
# Names of your existing hotspot objects may differ: check with
#   /ip hotspot print ; /ip hotspot profile print
:local portal "@PORTAL_ADDRESS@"
:local radius "@RADIUS_CLIENT_IP@"
:local publicHost "@PUBLIC_HOST@"
:local hotspotNet "@HOTSPOT_NET@"
:local services {@SERVICE_LIST@}
:local adminDevices {@ADMIN_LIST@}
:local secret "CHANGE-ME-same-as-clients.conf-in-LXC-102"
:local hsprofile "hsprof1"
:local sharedMember 4

# 1. RADIUS for the hotspot. PAP is required: the portal's one-time token travels as the password.
#    Added once; a later import only updates the address, so the secret you set is kept.
:if ([:len [/radius find comment="media portal"]] = 0) do={
    /radius add service=hotspot address=$radius secret=$secret timeout=3s comment="media portal"
} else={
    /radius set [find comment="media portal"] address=$radius
}
/ip hotspot profile set [find name=$hsprofile] use-radius=yes radius-accounting=yes \
    radius-interim-update=5m login-by=http-pap nas-port-type=wireless-802.11

# 2. User profiles: names must match the Mikrotik-Group the portal returns (guest/member/internet/admin).
#    The portal decides each login's tier (from LLDAP groups and suspensions) and its time and speed
#    limits. Each profile only puts the device's address in an address list (removed again when it
#    logs out), which the rules in step 6 turn into network access.
#    shared-users > 1 lets one account be used on several devices (phone + laptop).
:foreach t in={"guest";"member";"internet";"admin"} do={
    :local shared $sharedMember
    :if ($t = "guest") do={ :set shared 1 }
    :if ([:len [/ip hotspot user profile find name=$t]] = 0) do={ /ip hotspot user profile add name=$t }
    /ip hotspot user profile set [find name=$t] shared-users=$shared address-list=("media-" . $t)
}

# 3. Before login, clients may reach only the portal (HTTP and HTTPS login, sign-up and /ca pages).
/ip hotspot walled-garden ip remove [find where comment="media portal"]
#    Only the web ports: a rule without ports would let anyone on the open Wi-Fi reach SSH and every
#    other service on the portal's machine before logging in.
/ip hotspot walled-garden ip add dst-address=$portal protocol=tcp dst-port=80 action=accept comment="media portal"
/ip hotspot walled-garden ip add dst-address=$portal protocol=tcp dst-port=443 action=accept comment="media portal"
#    The portal's public HTTPS name answers with its LAN address here, so phones reach it before login.
/ip dns static remove [find where comment="media portal"]
:if ([:len $publicHost] > 0) do={ /ip dns static add name=$publicHost address=$portal comment="media portal" }

# 4. Let the router accept the portal's REST disconnect calls (Sessions page, Suspend).
#    Created once with the password below; change it on the router and put the same password in
#    portal.env (ROUTER_PASS). Later imports keep it.
:if ([:len [/user group find name=portal-kick]] = 0) do={ /user group add name=portal-kick policy=read,write,api,rest-api }
:if ([:len [/user find name=portal]] = 0) do={
    /user add name=portal group=portal-kick password="CHANGE-ME" address=($portal . "/32")
} else={
    /user set [find name=portal] group=portal-kick address=($portal . "/32")
}
/ip service set www-ssl disabled=no address=($portal . "/32")
# ROUTER_URL=https://10.20.0.1 (use the router's LAN address). www-ssl needs a certificate, see the
# README ("Router settings the script does not make").

# 5. Upload the generated hotspot-login.html to the router as hotspot/login.html (Files menu, or ftp/scp).
#    It sends unauthenticated clients to the portal with their MAC address.

# 6. Network access per tier, for every device on the Wi-Fi ($hotspotNet):
#      everyone (also before login)  the portal and Caddy (the app sites), HTTP and HTTPS only
#      admin                         everything: the LAN machines and the internet (admin logins,
#                                    and the ADMIN_NETS devices such as the bound admin laptop)
#      internet                      the internet as well (not the LAN machines)
#      guest, member                 nothing else (no internet)
#    Guests and members reach the same sites; the apps themselves refuse guests (only the guest
#    Jellyfin account works for them). Everything sits in its own chain, media-tiers, entered from
#    the top of the forward chain; rules from earlier imports are replaced.
/ip firewall filter remove [find where comment~"^media tiers"]
/ip firewall address-list remove [find where comment="media tiers"]
:foreach a in=$services do={ /ip firewall address-list add list=media-services address=$a comment="media tiers" }
:foreach a in=$adminDevices do={ /ip firewall address-list add list=media-admin address=$a comment="media tiers" }
:foreach n in={"10.0.0.0/8";"172.16.0.0/12";"192.168.0.0/16";"100.64.0.0/10"} do={
    /ip firewall address-list add list=media-private address=$n comment="media tiers"
}
# Verify that the source still has at least one active tier before accepting conntrack.
# Each profile adds its source address to one of these lists; a kick removes that entry.
/ip firewall filter add chain=media-tier-check src-address-list=media-guest action=return \
    comment="media tiers: active guest"
/ip firewall filter add chain=media-tier-check src-address-list=media-member action=return \
    comment="media tiers: active member"
/ip firewall filter add chain=media-tier-check src-address-list=media-internet action=return \
    comment="media tiers: active internet"
/ip firewall filter add chain=media-tier-check src-address-list=media-admin action=return \
    comment="media tiers: active admin"
/ip firewall filter add chain=media-tier-check action=drop comment="media tiers: no active tier"
/ip firewall filter add chain=media-tiers action=jump jump-target=media-tier-check \
    comment="media tiers: validate active tier"
/ip firewall filter add chain=media-tiers connection-state=established,related action=accept \
    comment="media tiers: replies"
/ip firewall filter add chain=media-tiers dst-address-list=media-services protocol=tcp dst-port=80,443 \
    action=accept comment="media tiers: portal and app sites"
/ip firewall filter add chain=media-tiers src-address-list=media-admin action=accept \
    comment="media tiers: admin, everything"
/ip firewall filter add chain=media-tiers src-address-list=media-internet dst-address-list=!media-private \
    action=accept comment="media tiers: internet tier"
/ip firewall filter add chain=media-tiers action=drop comment="media tiers: everything else from the Wi-Fi"
:local first [/ip firewall filter find where dynamic=no and !(comment~"^media tiers")]
:if ([:len $first] > 0) do={
    # Replies to the Wi-Fi clients are accepted here, ahead of any fasttrack rule. Fasttrack marks a
    # connection when it sees its first reply and from then on skips the whole firewall, so a kick,
    # a logout or a suspension would not stop a stream that is already running.
    /ip firewall filter add chain=forward dst-address=$hotspotNet connection-state=established,related \
        action=accept comment="media tiers: replies to Wi-Fi clients" place-before=[:pick $first 0]
    /ip firewall filter add chain=forward src-address=$hotspotNet action=jump jump-target=media-tiers \
        comment="media tiers: Wi-Fi clients" place-before=[:pick $first 0]
} else={
    /ip firewall filter add chain=forward src-address=$hotspotNet action=jump jump-target=media-tiers \
        comment="media tiers: Wi-Fi clients"
}
:put "Media portal settings applied. Check: /ip firewall filter print where comment~\"media tiers\""
