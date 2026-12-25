"""Snapshot generator: redaction correctness and offline generation."""

import os

import httpx
import pytest

from patchbay.snapshot import scrub_config


def test_scrub_config_redacts_secret_lines():
    cfg = """hostname sw1
snmp-server community s3cretRO ro
username admin password 7 0257552a6a44
enable super-user-password 8 $1$Qn$abcdef123
interface ethernet 1/1/1
 port-name uplink to core [3]
snmp-server user patchbay-ro auth sha authkey123 priv aes privkey456
tacacs-server key sharedkey
"""
    out, n = scrub_config(cfg)
    assert "s3cretRO" not in out
    o2, _ = scrub_config("username bob otp_seed GEZDGNBVGY3TQOJQ\nhostname sw1")
    assert "GEZDGNBVGY" not in o2 and "hostname sw1" in o2
    assert "0257552a6a44" not in out
    assert "$1$Qn$abcdef123" not in out
    assert "authkey123" not in out and "privkey456" not in out
    assert "sharedkey" not in out
    # context survives; innocent lines untouched
    assert "hostname sw1" in out
    assert "port-name uplink to core [3]" in out
    assert "snmp-server community <redacted>" in out
    assert n >= 5


@pytest.mark.parametrize("brk", ["\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\u2028",
                                 "\u2029"])
def test_scrub_config_keeps_a_secrets_line_whole_across_other_breaks(brk):
    """Only \\n, \\r\\n, and \\r end a line: a secret with another of
    str.splitlines()'s breaks in it is redacted whole, never only up to it."""
    out, n = scrub_config(f"hostname sw1\r\nusername admin password abc{brk}def\rend\n")
    assert "def" not in out and n == 1
    assert out == "hostname sw1\nusername admin password <redacted>\nend"


def test_scrub_config_drops_private_key_blocks():
    cfg = ("interface 1\n-----BEGIN RSA PRIVATE KEY-----\nMIIabc\nMIIdef\n"
           "-----END RSA PRIVATE KEY-----\ninterface 2\n")
    out, n = scrub_config(cfg)
    assert "MIIabc" not in out and "MIIdef" not in out
    assert "interface 1" in out and "interface 2" in out
    assert "<redacted: private key block>" in out


def test_scrub_config_covers_oxidized_secret_forms():
    """#93: these forms came through with a redaction count of 0 — XML
    elements in a firewall config.xml Oxidized backed up, IOS key chains,
    ISAKMP and OSPF MD5 keys, SNMP host communities, any PEM key block, and
    MikroTik `key=value` pairs whose value the keyword pattern swallowed."""
    cases = {
        "<prv>FAKEPRVB64</prv>": "FAKEPRVB64",
        "<privatekey>FAKEWGKEY=</privatekey>": "FAKEWGKEY",
        "<tls>FAKETLSB64==</tls>": "FAKETLSB64",
        "<apikey>fakeapikey0123</apikey>": "fakeapikey0123",
        "<Key>FAKE-psk</Key>": "FAKE-psk",
        "<ldap_bindpw>FAKE-bind</ldap_bindpw>": "FAKE-bind",
        "  key-string 7 0000FAKE0000": "0000FAKE0000",
        " ip ospf message-digest-key 1 md5 7 1111FAKE1111": "1111FAKE1111",
        "snmp-server host 192.0.2.9 version 2c FakeHostComm": "FakeHostComm",
        "snmp-server host 192.0.2.9 traps version 2c FakeTrapComm": "FakeTrapComm",
        "snmp-server host 192.0.2.9 FakeV1Comm": "FakeV1Comm",
        "crypto isakmp key 0 FakeIsakmpKey address 192.0.2.1": "FakeIsakmpKey",
        " tunnel key 8675309": "8675309",
        "-----BEGIN OpenVPN Static key V1-----\nfeedfacefeedface\n"
        "-----END OpenVPN Static key V1-----": "feedface",
        "set [ find default=yes ] wpa2-pre-shared-key=FakeWifiKey":
            "FakeWifiKey",
        # IOS-XE `tacacs server` / `radius server` blocks: a bare key line
        " key 7 0000FAKETAC0000": "0000FAKETAC0000",
        " key 0 FakeRadiusKey": "FakeRadiusKey",
        " server-private 192.0.2.7 timeout 5 key 7 FAKESPKEY": "FAKESPKEY",
        # MikroTik
        "/ip ipsec identity add peer=p1 preshared-key=FakeIkeKey":
            "FakeIkeKey",
        "/interface wifi security set sec1 passphrase=FakeWifiPass": "FakeWifiPass",
        "/routing bgp connection set peer1 tcp-md5-key=FakeBgpMd5": "FakeBgpMd5",
        # HSRP / VRRP
        "standby 1 authentication FakeHsrpBare": "FakeHsrpBare",
        "standby 1 authentication text FakeHsrpText": "FakeHsrpText",
        "vrrp 7 authentication text FakeVrrpText": "FakeVrrpText",
        " authentication text FakeNxosVrrp": "FakeNxosVrrp",
        # OpenWrt UCI (`uci export`), Aruba Instant/AOS management users
        "\toption key 'FakeWifiKey2'": "FakeWifiKey2",
        "\toption key1 's:FakeWep'": "FakeWep",
        "\toption password 'FakePppPw'": "FakePppPw",
        "\toption psk 'FakeUciPsk'": "FakeUciPsk",
        "\toption private_key 'FakeWgPriv='": "FakeWgPriv",
        "\toption preshared_key 'FakeWgPsk='": "FakeWgPsk",
        "mgmt-user admin FakeArubaPw": "FakeArubaPw",
        "mgmt-user ops read-only FakeArubaHash": "FakeArubaHash",
        # pfSense notification tokens in a config.xml Oxidized backed up
        "<telegram><api>FAKE-tg-token</api></telegram>": "FAKE-tg-token",
    }
    for line, secret in cases.items():
        out, n = scrub_config(line)
        assert secret not in out, line
        assert n >= 1, line


# (label, line, secret that must not survive). Every value is fictional.
SECRET_LINES = [
    # Cisco IOS / IOS-XE
    ("ios enable secret", "enable secret 9 $9$abcDEF$ghiJKL1234567", "ghiJKL1234567"),
    ("ios enable password", "enable password S3cr3tEn4ble", "S3cr3tEn4ble"),
    ("ios username secret", "username admin privilege 15 secret 0 Adm1nPw!", "Adm1nPw!"),
    ("ios snmp community", "snmp-server community Publ1cRW RW", "Publ1cRW"),
    ("ios snmp host", "snmp-server host 192.0.2.10 version 2c TrapC0mm", "TrapC0mm"),
    ("ios snmp user", "snmp-server user mon grp v3 auth sha AuthPw111 priv aes 128 PrivPw222", "AuthPw111"),
    ("ios tacacs key", "tacacs-server key 7 0822455D0A16", "0822455D0A16"),
    ("ios radius key", "radius-server key R4diusK3y", "R4diusK3y"),
    ("ios radius block key", " key 7 1511021F0725", "1511021F0725"),
    ("ios key-string", "  key-string 7 KeyStr1ng99", "KeyStr1ng99"),
    ("ios isakmp key", "crypto isakmp key IsakmpPSK1 address 0.0.0.0", "IsakmpPSK1"),
    ("ios keyring psk", "  pre-shared-key address 0.0.0.0 0.0.0.0 key KeyringPSK2", "KeyringPSK2"),
    ("ios ikev2 psk", "  pre-shared-key local Ikev2Local3", "Ikev2Local3"),
    ("ios ospf md5", " ip ospf message-digest-key 1 md5 OspfMd5Key", "OspfMd5Key"),
    ("ios ospf authkey", " ip ospf authentication-key OspfAuthK", "OspfAuthK"),
    ("ios bgp password", " neighbor 192.0.2.1 password 7 BgpPw0987", "BgpPw0987"),
    ("ios nhrp auth", " ip nhrp authentication NhrpK3y", "NhrpK3y"),
    ("ios hsrp", " standby 1 authentication HsrpPw1", "HsrpPw1"),
    ("ios vrrp text", " vrrp 1 authentication text VrrpPw1", "VrrpPw1"),
    ("ios vtp", "vtp password VtpPw123", "VtpPw123"),
    ("ios ntp", "ntp authentication-key 1 md5 NtpKey77 7", "NtpKey77"),
    ("ios wlan psk", " security wpa akm psk set-key ascii 0 WlanPsk88", "WlanPsk88"),
    ("ios ppp chap", " ppp chap password 0 ChapPw55", "ChapPw55"),
    ("ios isis area pw", " area-password IsisArea1", "IsisArea1"),
    ("ios config-key", "key config-key password-encrypt MasterK3y", "MasterK3y"),
    ("ios l2tp", " digest secret L2tpS3c", "L2tpS3c"),
    ("ios ftp", "ip ftp password FtpPw44", "FtpPw44"),
    # ASA
    ("asa failover key", "failover key FailoverK3y", "FailoverK3y"),
    ("asa aaa key", " key AaaK3y99", "AaaK3y99"),
    ("asa tunnel-group psk", " ikev1 pre-shared-key TgPsk01", "TgPsk01"),
    ("asa ikev2 remote psk", " ikev2 remote-authentication pre-shared-key TgPsk02", "TgPsk02"),
    ("asa ldap", " ldap-login-password LdapPw1", "LdapPw1"),
    # NX-OS
    ("nxos snmp user", "snmp-server user admin network-admin auth md5 0xAABBCCDD priv 0xEEFF0011 localizedkey", "0xAABBCCDD"),
    ("nxos tacacs host", "tacacs-server host 192.0.2.5 key 7 \"TacK3yNx\"", "TacK3yNx"),
    # Arista
    ("eos username", "username admin privilege 15 role network-admin secret sha512 $6$salt$HASHVALUEabc", "HASHVALUEabc"),
    ("eos terminattr cvauth", "   exec /usr/bin/TerminAttr -cvaddr=192.0.2.9:9910 -cvauth=key,CvSharedK3y -taillogs", "CvSharedK3y"),
    ("eos radius", "radius-server host 192.0.2.7 key 7 EosRad1", "EosRad1"),
    # Junos
    ("junos root pw", "set system root-authentication encrypted-password \"$6$abc$JunosHash1\"", "JunosHash1"),
    ("junos snmp", "set snmp community JnCommunity authorization read-only", "JnCommunity"),
    ("junos ike psk", "set security ike policy P pre-shared-key ascii-text \"$9$JnPskEnc\"", "JnPskEnc"),
    ("junos hier secret", "            secret \"$9$JnRadSec\"; ## SECRET-DATA", "JnRadSec"),
    ("junos hier md5 key", "                md5 1 key \"$9$JnOspfK\"; ## SECRET-DATA", "JnOspfK"),
    ("junos hier key plain-ish", "    authentication-key \"$9$JnBgpK\"; ## SECRET-DATA", "JnBgpK"),
    # MikroTik
    ("ros wpa2", "/interface wireless security-profiles set [ find default=yes ] authentication-types=wpa2-psk mode=dynamic-keys wpa2-pre-shared-key=RosWpa2Key", "RosWpa2Key"),
    ("ros wireguard", "add listen-port=13231 mtu=1420 name=wg0 private-key=\"RosWgPrivKeyBase64AAAAAAAAAAAAAAAAAAAAAAAA=\"", "RosWgPrivKey"),
    ("ros wg peer psk", "add allowed-address=198.18.0.2/32 interface=wg0 preshared-key=\"RosWgPskBase64=\" public-key=\"pub=\"", "RosWgPsk"),
    ("ros ppp secret", "add name=vpnuser password=RosPppPw profile=default", "RosPppPw"),
    ("ros ipsec secret", "add peer=p1 secret=RosIpsecS", "RosIpsecS"),
    ("ros radius", "add address=192.0.2.3 secret=RosRadS service=login", "RosRadS"),
    ("ros snmp v3", "add authentication-password=RosSnmpA encryption-password=RosSnmpE name=mon security=private", "RosSnmpA"),
    ("ros email", "/tool e-mail set address=192.0.2.4 from=x user=y password=RosMailPw", "RosMailPw"),
    ("ros pppoe", "add interface=ether1 name=pppoe-out1 password=RosPppoePw user=isp", "RosPppoePw"),
    ("ros wifi passphrase", "add authentication-types=wpa2-psk,wpa3-psk name=sec1 passphrase=RosWifiPass", "RosWifiPass"),
    # FortiOS
    ("fgt admin pw", "        set password ENC SH2FortiAdminHash", "SH2FortiAdminHash"),
    ("fgt psksecret", "        set psksecret ENC FortiPskEnc", "FortiPskEnc"),
    ("fgt radius secret", "        set secret ENC FortiRadEnc", "FortiRadEnc"),
    ("fgt tacacs key", "        set key ENC FortiTacKeyEnc", "FortiTacKeyEnc"),
    ("fgt snmp auth-pwd", "        set auth-pwd ENC FortiSnmpAuthEnc", "FortiSnmpAuthEnc"),
    ("fgt snmp priv-pwd", "        set priv-pwd ENC FortiSnmpPrivEnc", "FortiSnmpPrivEnc"),
    ("fgt wifi passphrase", "        set passphrase ENC FortiWifiEnc", "FortiWifiEnc"),
    ("fgt ha password", "        set password ENC FortiHaEnc", "FortiHaEnc"),
    ("fgt api-key", "        set api-key ENC FortiApiKeyEnc", "FortiApiKeyEnc"),
    ("fgt ldap", "        set password ENC FortiLdapEnc", "FortiLdapEnc"),
    ("fgt ppk-secret", "        set ppk-secret ENC FortiPpkEnc", "FortiPpkEnc"),
    ("fgt ntp key", "                set key ENC FortiNtpEnc", "FortiNtpEnc"),
    ("fgt md5-keys", "                set md5-keys 1 FortiMd5Enc", "FortiMd5Enc"),
    ("fgt sae-password", "        set sae-password ENC FortiSaeEnc", "FortiSaeEnc"),
    ("fgt fortitoken seed", "        set seed FortiSeedEnc", "FortiSeedEnc"),
    # Netgear / ProCurve / Aruba / Comware / Huawei / VyOS / EdgeOS
    ("netgear users passwd", "users passwd \"admin\" encrypted NgEncPw", "NgEncPw"),
    ("netgear radius key", "radius server key auth 192.0.2.1 encrypted NgRadEnc", "NgRadEnc"),
    ("procurve manager", "password manager user-name \"admin\" sha1 \"PcSha1Hash\"", "PcSha1Hash"),
    ("aoscx user", "user admin group administrators password ciphertext AQBapCxPw", "AQBapCxPw"),
    ("comware radius key", " key authentication cipher $c$3$ComwareRad", "ComwareRad"),
    ("comware snmp usm", "snmp-agent usm-user v3 u g authentication-mode sha cipher $c$3$CwAuth privacy-mode aes128 cipher $c$3$CwPriv", "CwAuth"),
    ("huawei ospf auth", " authentication-mode md5 1 cipher %^%#HwOspfCipher%^%#", "HwOspfCipher"),
    ("huawei isis auth", " isis authentication-mode md5 cipher %^%#HwIsisCipher%^%#", "HwIsisCipher"),
    ("huawei local-user", " local-user admin password irreversible-cipher $1a$HwLocalHash$", "HwLocalHash"),
    ("huawei radius shared-key", " radius-server shared-key cipher %^%#HwRadCipher%^%#", "HwRadCipher"),
    ("vyos wg", "set interfaces wireguard wg0 private-key VyosWgPrivKey=", "VyosWgPrivKey"),
    ("edgeos plaintext", "                plaintext-password EdgePlainPw", "EdgePlainPw"),
    ("edgeos ipsec", "                pre-shared-secret EdgeIpsecPsk", "EdgeIpsecPsk"),
    # WireGuard / ini-style
    ("wg conf privkey", "PrivateKey = WgConfPrivKeyBase64AAAAAAAAAAAAAAAAAAAAA=", "WgConfPrivKey"),
    ("wg conf psk", "PresharedKey = WgConfPskBase64AAAA=", "WgConfPsk"),
    # tokens / api keys in text configs
    ("yaml api_key", "  api_key: TxtApiKey123456", "TxtApiKey123456"),
    ("yaml token", "  token: TxtTok3n987654", "TxtTok3n987654"),
    ("json apikey", '  "apiKey": "JsonApiKeyZZ",', "JsonApiKeyZZ"),
    ("bearer", "  Authorization: Bearer BearerTok3nXYZ", "BearerTok3nXYZ"),
    # OPNsense / pfSense XML
    ("xml password", "      <password>$2y$10$OpnBcryptHash</password>", "OpnBcryptHash"),
    ("xml prv", "    <prv>LS0tLS1CRUdJTiBQUklWQVRFIEtFWS0tLS0tCk1JSUV2Z0lC</prv>", "LS0tLS1CRUdJTiBQUklWQVRFIEtFWS0tLS0tCk1JSUV2Z0lC"),
    ("xml ldap bindpw", "    <ldap_bindpw>OpnLdapBind</ldap_bindpw>", "OpnLdapBind"),
    ("xml radius secret", "    <radius_secret>OpnRadSec</radius_secret>", "OpnRadSec"),
    ("xml apikeys secret", "        <secret>$6$x$OpnApiSecretHash</secret>", "OpnApiSecretHash"),
    ("xml ipsec psk", "      <pre-shared-key>OpnIpsecPsk</pre-shared-key>", "OpnIpsecPsk"),
    ("xml wg privkey", "          <privkey>OpnWgPrivKey=</privkey>", "OpnWgPrivKey"),
    ("xml rocommunity", "    <rocommunity>OpnSnmpRO</rocommunity>", "OpnSnmpRO"),
    ("xml acme cf token", "        <dns_cf_token>OpnCfToken</dns_cf_token>", "OpnCfToken"),
    ("xml api (pfsense telegram)", "      <api>123456:PfTelegramTok</api>", "PfTelegramTok"),
    ("xml ddns", "      <username>u</username><password>OpnDdnsPw</password>", "OpnDdnsPw"),
    ("xml attr secret", '    <item name="x" password="OpnAttrPw"/>', "OpnAttrPw"),
    ("xml webhook url", "      <url>https://hooks.example.net/services/T000/B000/XoxWebhookSecret</url>", "XoxWebhookSecret"),
    ("xml cdata", "    <password><![CDATA[OpnCdataPw]]></password>", "OpnCdataPw"),
    ("xml openvpn static", "    <shared_key>IyBPcGVuVlBOIHN0YXRpYw==</shared_key>", "IyBPcGVuVlBOIHN0YXRpYw=="),
    ("xml dhcp ddnsdomainkey", "      <ddnsdomainkey>OpnDdnsKey==</ddnsdomainkey>", "OpnDdnsKey=="),
    ("xml tailscale authkey", "      <authKey>tskey-auth-OpnTsKey</authKey>", "OpnTsKey"),
    ("xml smtp", "      <smtp_password>OpnSmtpPw</smtp_password>", "OpnSmtpPw"),
    ("xml user md5 (legacy)", "      <md5-hash>OpnMd5Hash</md5-hash>", "OpnMd5Hash"),
    ("xml nut", "      <password>OpnNutPw</password>", "OpnNutPw"),
    ("xml captive voucher", "      <vouchersync_pass>OpnVoucher</vouchersync_pass>", "OpnVoucher"),
    ("xml dyndns nsupdate key", '      <keydata>OpnTsigKeyData</keydata>', "OpnTsigKeyData"),
    ("xml url with userinfo", "      <url>https://user:OpnUrlPw@example.net/x</url>", "OpnUrlPw"),
    # #155 review: forms the line rules missed
    ("ikev2 remote pre-share", " authentication remote pre-share key IkeRemoteKey", "IkeRemoteKey"),
    ("ikev2 local pre-share", " authentication local pre-share key IkeLocalKey", "IkeLocalKey"),
    ("aireos radius auth", "config radius auth add 1 192.0.2.1 1812 ascii AireosRadSecret", "AireosRadSecret"),
    ("aireos radius acct", "config radius acct add 1 192.0.2.1 1813 ascii AireosAcctSecret", "AireosAcctSecret"),
    ("panos api-key", "set deviceconfig system api-key PanApiKey", "PanApiKey"),
    ("ios pkcs12 import", "crypto pki import TP pkcs12 data MIIKqQIBAzCCCm8GCSqGSIb3DQEHAaCCCmAEggpcMIIKWDCCBQ8GCSqGSIb3DQEHBqCCBQAwggT8AgEAMIIE9QYJKoZIhvcNAQcBMBwGCiqGSIb3DQEMAQYwDgQI", "MIIKqQIBAzCCCm8G"),
    ("webhook token url", "<url>https://hooks.example.net/services/T0AAAA/B0BBBB/qR7sT8uV9wX0yZ1aB2cD3eF4</url>", "qR7sT8uV9wX0yZ1aB2cD3eF4"),
    ("url query token", "  update-url https://updates.example.net/check?key=QueryTok3n", "QueryTok3n"),
    ("xml subscription", "<firmware><subscription>ABCD-1234-EFGH-5678</subscription></firmware>", "ABCD-1234-EFGH-5678"),
    ("huawei cipher after password", " local-user ops password %^%#HwBareCipher%^%#", "HwBareCipher"),
    # a keyword inside a longer word redacts from the word's start
    ("keyword inside a token", "  notify-id AbCdSecretXyZ", "AbCdSecret"),
    # #155 second review
    ("htpasswd apr1", "admin:$apr1$abc$HtHash66", "HtHash66"),
    ("shadow yescrypt", "root:$y$j9T$saltsaltsalt$YesHashYesHash:19000:0:99999:7:::", "YesHashYesHash"),
    ("yaml yescrypt", "  password: $y$j9T$s$YesHash2", "YesHash2"),
    ("netplan wg private", "      private: kPq3n8sT0rUvW2xYz9aBcDeFgHiJkLmNoPqRsTuVwXy=", "kPq3n8sT0rUvW2xYz9"),
    ("xml attr key", '<peer key="AttrKey55" addr="192.0.2.1"/>', "AttrKey55"),
    ("ini pass", "pass = IniPass11", "IniPass11"),
    ("ini pwd", "pwd=PwdOnly22", "PwdOnly22"),
    # #182
    ("icx vrrp text auth", " ip vrrp auth-type simple-text-auth VrrpTxt31", "VrrpTxt31"),
    ("icx vrrp md5 auth", " ip vrrp auth-type md5-auth VrrpMd532", "VrrpMd532"),
    ("ios radius dynamic-author", " client 192.0.2.9 server-key DynAuth33", "DynAuth33"),
    ("ios radius dynamic-author type 7", " client 192.0.2.9 server-key 7 0822455D0A34", "0822455D0A34"),
    ("ospfv3 auth ipsec", " ipv6 ospf authentication ipsec spi 256 md5 0123456789abcdef0123456789abcd35",
     "0123456789abcdef0123456789abcd35"),
    ("ospfv3 auth ipsec type 7", " ospfv3 authentication ipsec spi 257 sha1 7 0822455D0A36",
     "0822455D0A36"),
    ("ospfv3 encryption ipsec", " ipv6 ospf encryption ipsec spi 258 esp aes-cbc 128 EncKey37 sha1 AuthKey37",
     "Key37"),
    ("comware securityname", "snmp-agent target-host trap address udp-domain 192.0.2.7 params securityname Comm38 v2c",
     "Comm38"),
    ("comware usm-user", "snmp-agent usm-user v3 u1 g1 authentication-mode sha "
     "0123456789abcdef0123456789abcdef01234539 privacy-mode aes128 fedcba9876543210fedcba9876543210fedcba39",
     "39"),
    ("comware usm-user privacy only", "snmp-agent usm-user v3 u1 g1 privacy-mode aes128 PrivOnly40", "PrivOnly40"),
    ("ldap bindpw", "bindpw BindPw41", "BindPw41"),
    ("ldap bind_pw", "  bind_pw: BindPw42", "BindPw42"),
    ("ldap prefixed bindpw", "ldap_bindpw = BindPw42a", "BindPw42a"),
    ("env bind pw", "AUTH_LDAP_BIND_PW=BindPw42b", "BindPw42b"),
    ("net-snmp trapsess", "trapsess -v 2c -c TrapSess49 192.0.2.8", "TrapSess49"),
    ("xml license stray lt", '<license note="a<b">LIC-50-FAKE</license>', "LIC-50-FAKE"),
    ("net-snmp createUser", "createUser u1 SHA AuthPass43 AES PrivPass43", "Pass43"),
    ("net-snmp trapsink", "trapsink 192.0.2.8 TrapComm44", "TrapComm44"),
    ("net-snmp trap2sink", "trap2sink 192.0.2.8 TrapComm45", "TrapComm45"),
    ("net-snmp informsink", "informsink 192.0.2.8 InformComm46", "InformComm46"),
    ("net-snmp com2sec", "com2sec local 192.0.2.0/24 C2sComm47", "C2sComm47"),
    ("net-snmp com2sec context", "com2sec6 -Cn ctx local 2001:db8::/32 C2sComm48", "C2sComm48"),
]


@pytest.mark.parametrize("label,line,secret", SECRET_LINES,
                         ids=[c[0] for c in SECRET_LINES])
def test_scrub_config_redacts_each_vendor_form(label, line, secret):
    out, n = scrub_config(line)
    assert secret not in out, out
    assert n >= 1


def test_scrub_config_redacts_multiline_forms():
    b64 = "kPq3n8sT0rUvW2xYz9aBcDeFgHiJkLmNoPqRsTuVwXy="
    out, _ = scrub_config(f"[Interface]\nPrivateKey = {b64}\nAddress = 198.18.0.2/32\n"
                          f"[Peer]\nPresharedKey = {b64}\nPublicKey = pubkeyQUJD=\n")
    assert b64 not in out
    assert "Address = 198.18.0.2/32" in out and "PublicKey = pubkeyQUJD=" in out


HASHES = ["$6$salt$hash6", "$1$salt$hash1", "$2y$10$bcrypthash", "$2b$12$bcrypthash2b",
          "$apr1$salt$hashapr", "$y$j9T$salt$hashy", "$gy$j9T$salt$hashgy",
          "$9$junoshash", "$argon2id$v=19$m=65536,t=3,p=4$c2FsdA$argonhash",
          "$pbkdf2-sha256$29000$salt$pbkdfhash", "$scrypt$ln=16,r=8,p=1$salt$scrypthash",
          "$sha512$5000$salt$sha512hash", "$SHA512$5000$salt$UPPERhash"]


@pytest.mark.parametrize("hashed", HASHES)
def test_scrub_config_redacts_each_hash_scheme(hashed):
    out, n = scrub_config(f"admin:{hashed}:19000:0:99999:7:::")
    assert hashed not in out and hashed.rsplit("$", 1)[1] not in out and n == 1


@pytest.mark.parametrize("hashed", HASHES)
def test_scrub_config_keeps_redacting_after_a_hash(hashed):
    # the hash rule used to end the line's checks, so a keyword secret
    # after the hash survived
    line = ("set system login user admin authentication encrypted-password "
            f"{hashed} plain-text-password-value TopS3cret-4b2e")
    out, n = scrub_config(line)
    assert "TopS3cret-4b2e" not in out and hashed not in out
    assert n == 2
    out, _ = scrub_config(f"enable secret 5 {hashed} privilege 15 key ExtraK3y-7d1c")
    assert "ExtraK3y-7d1c" not in out and hashed not in out


def test_scrub_config_counts_each_kind_on_a_line():
    # a line with both URL userinfo and a hash counts both
    _, n = scrub_config("fetch https://u:UrlPw-3a1f@mirror.example.net/x $1$salt$hash")
    assert n == 2


def test_scrub_config_masks_url_userinfo_and_token_paths():
    out, _ = scrub_config("<url>https://user:UrlPw-77c1@mirror.example.net/pub</url>\n"
                          "<url>https://pkg.example.net/opnsense/24.7</url>\n"
                          "webhook https://hooks.example.net/services/T0/B0/AbCdEfGhIjKlMnOp")
    assert "UrlPw-77c1" not in out and "AbCdEfGhIjKlMnOp" not in out
    assert "<url>https://***@mirror.example.net/pub</url>" in out
    # a short path names a mirror, not a credential
    assert "<url>https://pkg.example.net/opnsense/24.7</url>" in out
    assert "https://hooks.example.net/<redacted>" in out


# lines that carry no secret and must come out as they went in: the
# patterns above stay off ordinary config
HARMLESS_LINES = [
    "hostname core1",
    "interface GigabitEthernet1/0/1",
    " description uplink to core1 port 24",
    " switchport mode trunk",
    "spanning-tree mode rstp",
    "vlan 30",
    " name iot",
    "ntp server 192.0.2.5",
    "logging host 192.0.2.6",
    "ip ssh pubkey-chain",
    "crypto key generate rsa modulus 2048",
    "ssl cipher-suite tls13-aes256-gcm-sha384",
    "ip ssh server algorithm encryption aes256-ctr aes128-ctr",
    "set system host-name fw1",
    "set interfaces ethernet eth0 address 198.51.100.2/24",
    "        set srcintf \"port1\"",
    "        set schedule \"always\"",
    "  <descr>lan to any</descr>",
    "  <url>https://pkg.example.net/opnsense</url>",
    "PublicKey = pubkeyQUJDREVGR0g=",
    "Endpoint = 192.0.2.50:51820",
    " encapsulation dot1Q 20",
    "sha256 e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
    "<password>redacted</password>",
    # IPsec proposals: `enc` here names an algorithm, not a value
    "/ip ipsec proposal set [ find default=yes ] enc-algorithms=aes-256-cbc,aes-128-cbc",
    "    set enc-algorithm aes256",
    "set system ntp server 192.0.2.5 key 1",
    "echo $HOME$PATH",
    "set banner motd $x$y$z",
    "  route-map RM permit 10 match tag $a$b$c",
    "  cost $5",
    "alias ll $a$b",
    "export PATH=$HOME/bin:$PATH",
    # near the #182 forms, with no secret on the line
    "snmp-agent usm-user v3 u1 g1",
    "trapsink 192.0.2.8",
    " ip vrrp auth-type simple-text-auth",
    " client 192.0.2.9",
    " ipv6 ospf authentication null",
]


@pytest.mark.parametrize("line", HARMLESS_LINES)
def test_scrub_config_keeps_each_harmless_line(line):
    out, n = scrub_config(line)
    assert out == line and n == 0


def test_scrub_config_one_line_key_block_does_not_swallow_the_rest():
    cfg = ("a -----BEGIN PRIVATE KEY-----FAKE-----END PRIVATE KEY-----\n"
           "hostname sw1\n")
    out, _ = scrub_config(cfg)
    assert "FAKE" not in out and "hostname sw1" in out


def test_scrub_config_block_state_follows_the_last_marker():
    """An END followed by a new BEGIN on one line stays inside a block."""
    cfg = ("-----BEGIN PRIVATE KEY-----\nFAKE1\n"
           "-----END PRIVATE KEY----- -----BEGIN RSA PRIVATE KEY-----\n"
           "FAKE2\n-----END RSA PRIVATE KEY-----\nhostname sw1")
    out, _ = scrub_config(cfg)
    assert "FAKE1" not in out and "FAKE2" not in out
    assert out.endswith("hostname sw1")


@pytest.mark.parametrize("make, k", [
    (lambda k: "interface x end " * k, 5375),     # the word END, ~344 KB at 4k
    (lambda k: "BEGIN end " * k, 8500),
    (lambda k: "PRIVATE KEY " + "end " * k, 20000),
    (lambda k: "-----BEGIN " * k, 7500),
    (lambda k: "-" * k, 75000),
    (lambda k: "http://" + "a" * k, 75000),
    (lambda k: "a1" * k, 37500),
    (lambda k: "%^%#" * k, 18750),
    (lambda k: "secret" * k, 12500),
    (lambda k: "x" + "Token" * k, 15000),
    (lambda k: "$abcdef$" * k, 30000),
    (lambda k: "key = " * k, 40000),
    (lambda k: "<a " * k, 2500),
    (lambda k: "<license " * k, 2500),
    (lambda k: '<license a="<" ' * k, 1500),
    (lambda k: "com2sec -Cn " * k, 10000),
    (lambda k: "authentication ipsec spi " * k, 4000),
    (lambda k: "createUser trapsink privacy-mode " * k, 4000),
], ids=["end", "begin-end", "private-key-end", "pem-begin", "dashes", "url",
        "alnum", "cipher", "secret", "token", "hash", "key-equals", "attrs",
        "license-attrs", "license-attr-lt", "com2sec", "ipsec-spi", "snmp-words"])
def test_scrub_config_stays_linear_on_long_lines(assert_linear, make, k):
    """An unbounded `.*?` after each BEGIN/END word rescanned the rest of
    the line per word: a 344 KB one-line config took seconds."""
    assert_linear(scrub_config, make, k)


def test_scrub_config_carries_no_stamps_off_host():
    """A stamp of a weak secret is a guessing oracle; the snapshot leaves
    the host, so stored stamps and fresh redactions both become the
    constant placeholder."""
    out, _ = scrub_config("<a><Key>redacted:0123abcd</Key><psk>FAKE</psk></a>")
    assert "0123abcd" not in out and "FAKE" not in out
    assert "redacted:" not in out


def test_scrub_config_keeps_stamps_only_when_asked():
    """The /configs pages keep the stored history's stamps, so a stamp
    after a keyword or under a scrubbed tag reads as already redacted,
    not as a secret; everywhere else they become the constant."""
    text = ("<a><Key>redacted:0123abcd</Key>\n"
            "<password>redacted:0123abcd</password>\n"
            "<license>redacted:0123abcd</license></a>")
    assert scrub_config(text, keep_stamps=True) == (text, 0)
    out, n = scrub_config(text)
    assert "0123abcd" not in out and out.count(">redacted<") == 3 and n == 0


def test_scrub_config_leaves_ordinary_lines_alone():
    cfg = ("hostname sw1\n"
           "interface GigabitEthernet0/1\n"
           " description uplink to core\n"
           " switchport mode trunk\n"
           "router ospf 1\n"
           " network 192.0.2.0 0.0.0.255 area 0\n"
           "ntp server 192.0.2.123\n"
           "snmp-server location rack 2\n"
           "key chain OSPF-KEYS\n"
           "standby 1 ip 192.0.2.254\n"
           "standby 1 priority 110\n"
           "vrrp 7 ip 192.0.2.253\n"
           "config wifi-iface 'default_radio0'\n"
           "\toption ssid 'Office'\n"
           "\toption encryption 'psk2'\n"
           "\toption persistent_keepalive '25'\n"
           "<interfaces><lan><if>em0</if><descr>LAN</descr></lan></interfaces>\n"
           "<system><hostname>fw1</hostname><domain>example.net</domain></system>\n"
           "-----BEGIN CERTIFICATE-----")
    out, n = scrub_config(cfg)
    assert out == cfg and n == 0


def test_snapshot_generates_offline(clean_env, tmp_path):
    # no LibreNMS, no Oxidized: the snapshot still renders — no graphs and no
    # configs sections, everything else intact (graceful degradation)
    from tests.test_web import seed

    seed(str(tmp_path / "test.db"))
    from patchbay.config import load_settings
    from patchbay.snapshot import write_snapshot

    clean_env.setenv("PATCHBAY_SNAPSHOT_DIR", str(tmp_path / "snaps"))
    path = write_snapshot(load_settings())
    t = path.read_text()
    assert "const SNAPSHOT = true" in t
    assert 'id="dev-sw1"' in t and 'id="dev-hyp1"' in t
    assert "3 devices, 3 up, 0 down · 1 VM, 1 up, 0 off" in t     # rail totals, frozen (#46, #567)
    # the device list's heading gives the header's two counts (#618)
    assert '<h2 id="devices">Devices (3), VMs (1)</h2>' in t
    # the routed view rides along (#50): its own svg, graph, and a VLAN row
    # anchor for its tags to jump to; the two map scripts share the page
    assert 'id="routed"' in t and "const rg = " in t
    assert '"key": "v24"' in t
    assert 'id="vlan-24"' in t
    assert t.count("const SNAPSHOT = true") == 2
    # lock toggles (#538): both maps ship one beside fit, pressed (locked)
    for lock_id in ("lockbtn", "r-lock"):
        assert f'id="{lock_id}"' in t
    assert t.count("🔒 locked</button>") == 2 and "🔓 unlocked</button>" not in t
    # defaults (#583): Evidence topology with hosts and zones on, Routes routed
    assert 'view: "evidence"' in t and 'hideoff: false, coreonly: false, hosts: true, unmhosts: true' in t
    assert 'view: "routes", load: "now"' in t and 'id="rview-routes" value="routes" checked' in t
    assert t.count("squares on a network's tag") == 1
    # no oxidized configured -> no configs SECTION (the intro prose mentions
    # the word, so match the heading, not the phrase)
    assert "<h2>Device configs (redacted)</h2>" not in t
    assert "forceSimulation" in t             # d3 inlined
    # no librenms -> no graphs, no error. Match the graph payload specifically:
    # the page also carries an inline SVG favicon, which is a data: URI too.
    assert "data:image/png" not in t
    assert (tmp_path / "snaps" / "patchbay-latest.html").exists()


def test_snapshot_carries_vpn_tunnels(clean_env, tmp_path):
    """Tunnels ride the break-glass file: on the map (build_topology_graph is
    shared) and as a table under the terminating firewall's device section."""
    import sqlite3

    from tests.test_web import seed

    db_path = str(tmp_path / "test.db")
    seed(db_path)
    c = sqlite3.connect(db_path)
    c.execute("INSERT INTO tunnels (device, type, name, peer, interface, "
              "status, last_handshake, detail, source, last_seen) VALUES "
              "('fw1', 'wireguard', 'site-b', '192.0.2.200:51820', 'wg1', "
              "'up', strftime('%s','now') - 90, 'allowed 172.16.44.0/24', "
              "'opnsense', strftime('%s','now'))")
    c.commit(); c.close()
    from patchbay.config import load_settings
    from patchbay.snapshot import write_snapshot

    clean_env.setenv("PATCHBAY_SNAPSHOT_DIR", str(tmp_path / "snaps"))
    t = write_snapshot(load_settings()).read_text()
    assert "192.0.2.200:51820" in t
    assert "WireGuard" in t
    assert "before generation" in t          # handshake age is humanized


def test_snapshot_counts_the_gateways(clean_env, tmp_path):
    """#767: beside the devices and VMs, the gateways that the rail counts."""
    import sqlite3

    from patchbay import db
    from tests.test_web import seed

    db_path = str(tmp_path / "test.db")
    seed(db_path)
    c = sqlite3.connect(db_path)
    c.row_factory = sqlite3.Row
    db.save_gateways(c, source="opnsense", rows=[
        {"name": "WAN_GW", "status": "Online"}, {"name": "WAN2_GW", "status": "Offline"},
        {"name": "VPN_GW", "status": "not monitored"}])
    c.commit(); c.close()
    from patchbay.config import load_settings
    from patchbay.snapshot import write_snapshot

    clean_env.setenv("PATCHBAY_SNAPSHOT_DIR", str(tmp_path / "snaps"))
    assert "3 gateways, 1 up, 1 down, 1 not monitored</nav>" in write_snapshot(
        load_settings()).read_text()


def test_snapshot_lists_every_address_of_guests_and_endpoints(clean_env, tmp_path):
    """#579: a VM's device card and the endpoint table carry the same "+N"
    pill and list as the live pages, with the script that opens them."""
    import re

    from tests.test_web import _addresses_db

    _addresses_db(tmp_path)
    from patchbay.config import load_settings
    from patchbay.snapshot import write_snapshot

    clean_env.setenv("PATCHBAY_SNAPSHOT_DIR", str(tmp_path / "snaps"))
    t = write_snapshot(load_settings()).read_text()
    card = t.split('id="dev-vm-a"', 1)[1].split("</section>", 1)[0]
    assert re.findall(r'class="addrs-n"[^>]*>(\+\d+)</button>', card) == ["+2"]
    assert '<td class="mono">2001:db8::a</td><td>vsphere guest</td>' in card
    endpoints = t.split("<h2>Endpoints (", 1)[1].split("</table>\n</div>", 1)[0]
    assert '<td class="mono">2001:db8::50</td><td>opnsense ndp, unifi client</td>' in endpoints
    assert t.count("document.addEventListener(\"pointerover\"") == 1


def test_snapshot_retention(clean_env, tmp_path):
    from tests.test_web import seed

    seed(str(tmp_path / "test.db"))
    from patchbay.config import load_settings
    from patchbay import snapshot as snap

    clean_env.setenv("PATCHBAY_SNAPSHOT_DIR", str(tmp_path / "snaps"))
    clean_env.setenv("PATCHBAY_SNAPSHOT_KEEP", "2")
    d = tmp_path / "snaps"
    d.mkdir()
    # nightlies on the three days before today: a bare 2 is the first of
    # each of the last 2 calendar days, so yesterday's survives with today's
    from datetime import datetime, timedelta
    old = [(datetime.now() - timedelta(days=n)).strftime("patchbay-%Y%m%d-000000.html")
           for n in (3, 2, 1)]
    for name in old:
        (d / name).write_text("old")
    path = snap.write_snapshot(load_settings())
    kept = sorted(p.name for p in d.rglob("patchbay-2*.html"))
    assert kept == [old[-1], path.name]


def test_last_poll_recorded(conn):
    from patchbay import db as pdb

    pdb.save_last_poll(conn, ["[ok]   librenms: 5 devices", "[fail] unifi: boom"])
    import json
    data = json.loads(pdb.get_state(conn, "last_poll"))
    assert data["lines"][1].startswith("[fail]")
    assert data["ts"] > 0


def test_snapshot_delivery_copies_and_survives_failure(clean_env, tmp_path):
    from tests.test_web import seed

    seed(str(tmp_path / "test.db"))
    from patchbay.config import load_settings
    from patchbay.snapshot import DeliveryError, write_snapshot
    import pytest as _pytest

    clean_env.setenv("PATCHBAY_SNAPSHOT_DIR", str(tmp_path / "snaps"))
    clean_env.setenv("PATCHBAY_SNAPSHOT_DELIVER_DIR", str(tmp_path / "offsite"))
    path = write_snapshot(load_settings())
    off = tmp_path / "offsite"
    assert (off / "patchbay-latest.html").exists()
    assert (off / path.parent.name / path.name).exists()   # its year folder
    assert not list(off.rglob(".*.part"))  # no half-written temporaries left

    # an unwritable destination must not cost us the local snapshot
    blocked = tmp_path / "blocked"
    blocked.write_text("not a directory")
    clean_env.setenv("PATCHBAY_SNAPSHOT_DELIVER_DIR", str(blocked))
    with _pytest.raises(DeliveryError):
        write_snapshot(load_settings())
    assert len(list((tmp_path / "snaps").rglob("patchbay-2*.html"))) >= 1


def test_daily_snapshot_fires_once(clean_env, conn):
    import time as _time
    from patchbay import snapshot as snap
    from patchbay.config import load_settings

    clean_env.setenv("PATCHBAY_SNAPSHOT_AT", "00:00")  # already passed today
    s = load_settings()
    assert snap.due_today(conn, s) is True
    snap.mark_done(conn)
    assert snap.due_today(conn, s) is False           # not twice in one day
    clean_env.setenv("PATCHBAY_SNAPSHOT_AT", "23:59")
    assert snap.due_today(conn, load_settings()) is False  # not yet today
    clean_env.setenv("PATCHBAY_SNAPSHOT_AT", "garbage")
    assert snap.due_today(conn, load_settings()) is False  # malformed = off


def test_snapshot_embeds_firewall_history_scrubbed(clean_env, tmp_path):
    # the latest patchbay-held firewall revision rides along, and the
    # snapshot's own scrubber runs over the already-redacted text anyway
    from tests.test_web import seed

    seed(str(tmp_path / "test.db"))
    import sqlite3

    from patchbay import db as pdb

    conn = sqlite3.connect(str(tmp_path / "test.db"))
    conn.row_factory = sqlite3.Row
    pdb.init(conn)
    old = "<opnsense><hostname>fw1</hostname></opnsense>"
    new = ("<opnsense><hostname>fw1</hostname>"
           "<community>leftover-snmp-secret</community>"
           "<Key>redacted:0123abcd</Key></opnsense>")
    conn.execute("INSERT INTO config_revisions (device, fetched_at, sha, message, "
                 "author, text) VALUES ('fw1', 1000, 'a', 'older', NULL, ?)", (old,))
    conn.execute("INSERT INTO config_revisions (device, fetched_at, sha, message, "
                 "author, text) VALUES ('fw1', 2000, 'b', 'newer', NULL, ?)", (new,))
    conn.commit()
    conn.close()

    from patchbay.config import load_settings
    from patchbay.snapshot import write_snapshot

    clean_env.setenv("PATCHBAY_SNAPSHOT_DIR", str(tmp_path / "snaps"))
    t = write_snapshot(load_settings()).read_text()
    assert "<h2>Device configs (redacted)</h2>" in t
    assert "hostname&gt;fw1" in t                  # the latest revision is in
    assert "leftover-snmp-secret" not in t         # second scrub layer caught it
    assert "0123abcd" not in t                     # no stamp leaves the host


def _librenms_down(clean_env, monkeypatch, tmp_path, exc=None):
    """A seeded DB with LibreNMS configured, every httpx.Client wired to a
    MockTransport whose handler raises `exc` — no socket is ever opened.
    Returns the list of requests the handler saw."""
    import httpx
    from tests.test_web import seed

    seed(str(tmp_path / "test.db"))
    clean_env.setenv("PATCHBAY_SNAPSHOT_DIR", str(tmp_path / "snaps"))
    clean_env.setenv("LIBRENMS_URL", "http://librenms.example.test")
    clean_env.setenv("LIBRENMS_TOKEN", "t0ken")
    seen: list[httpx.Request] = []

    def handler(request):
        seen.append(request)
        raise exc or httpx.ConnectError("refused", request=request)

    real = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: real(
        *a, **{**k, "transport": httpx.MockTransport(handler)}))
    return seen


def test_snapshot_survives_unreachable_librenms(clean_env, monkeypatch, tmp_path):
    """The outage the break-glass file exists for: LibreNMS is down, so the
    graphs are skipped with a note and the snapshot is still written."""
    seen = _librenms_down(clean_env, monkeypatch, tmp_path)
    from patchbay.config import load_settings
    from patchbay.snapshot import write_snapshot

    path = write_snapshot(load_settings())
    t = path.read_text()
    assert (tmp_path / "snaps" / "patchbay-latest.html").exists()
    assert 'id="dev-sw1"' in t and 'id="dev-hyp1"' in t       # tables intact
    assert "const SNAPSHOT = true" in t                        # topology intact
    assert "Traffic graphs unavailable" in t and "ConnectError" in t
    assert "data:image/png" not in t
    assert "librenms.example.test" not in t and "t0ken" not in t   # no URL or token leaks
    assert len(seen) == 1                      # two linked ports, one attempt


def test_snapshot_graph_timeouts_fail_fast_on_connect_but_wait_on_reads(
        clean_env, monkeypatch, tmp_path):
    """Short connect timeout so a blackholed host costs seconds; a generous
    read timeout so a slow-rendering LibreNMS keeps its graphs. The timeout
    is passed explicitly, never left at the 20 s default."""
    _librenms_down(clean_env, monkeypatch, tmp_path)
    from patchbay import snapshot, web
    from patchbay.config import load_settings

    got = []
    real = web.fetch_graph_image

    def spy(*a, **k):
        got.append(k.get("timeout"))
        return real(*a, **k)

    monkeypatch.setattr(web, "fetch_graph_image", spy)
    snapshot.generate(load_settings())
    assert got == [snapshot.GRAPH_TIMEOUT]
    assert snapshot.GRAPH_TIMEOUT.connect == 3 and snapshot.GRAPH_TIMEOUT.read == 15


def test_alert_snapshot_survives_unreachable_librenms(clean_env, monkeypatch, tmp_path):
    """snapshot-on-critical goes through the same generate()."""
    _librenms_down(clean_env, monkeypatch, tmp_path)
    from patchbay import snapshot
    from patchbay.config import load_settings

    path = snapshot.write_snapshot(load_settings(), alert_keep=5, stamp=1_700_000_000)
    assert path.exists() and "Traffic graphs unavailable" in path.read_text()


@pytest.mark.parametrize("exc", [
    httpx.ConnectError("refused"), httpx.ConnectTimeout("slow"),
    httpx.ReadTimeout("slow"), httpx.DecodingError("bad gzip"),
    httpx.TooManyRedirects("loop")], ids=lambda e: type(e).__name__)
def test_fetch_graph_image_wraps_every_request_error(clean_env, monkeypatch, tmp_path, exc):
    """httpx.RequestError, not just TransportError: a bad Content-Encoding
    (DecodingError) or a redirect loop is as unusable as a refused connection."""
    from patchbay import web
    from patchbay.config import load_settings

    _librenms_down(clean_env, monkeypatch, tmp_path, exc=exc)
    with pytest.raises(web.GraphSourceError) as ei:
        web.fetch_graph_image(load_settings(), "sw1", "1/0/1", "port_bits")
    assert str(ei.value) == type(exc).__name__


def test_fetch_graph_image_unconfigured_is_no_graph_not_an_error(clean_env, tmp_path):
    from patchbay import web
    from patchbay.config import load_settings

    assert web.fetch_graph_image(load_settings(), "sw1", "1/0/1", "port_bits") is None


@pytest.mark.parametrize("body, note", [
    ("<html>Sign in</html>", "Oxidized did not answer with JSON"),
    ('{"error": "login required"}', "Oxidized answered with an unexpected shape"),
    ('["a", "b"]', "Oxidized answered with an unexpected shape"),
])
def test_snapshot_notes_oxidized_answering_non_json(clean_env, tmp_path, monkeypatch,
                                                    body, note):
    """#128: a 200 that is not JSON (a proxy or SSO login page) is an
    unreachable source, not a failed snapshot."""
    import patchbay.web as web
    from patchbay.config import load_settings
    from patchbay.snapshot import write_snapshot
    from tests.test_web import seed

    seed(str(tmp_path / "test.db"))
    clean_env.setenv("OXIDIZED_URL", "http://ox.invalid")
    clean_env.setenv("PATCHBAY_SNAPSHOT_DIR", str(tmp_path / "snaps"))
    monkeypatch.setattr(web, "_ox_client", lambda settings: httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(
            200, text=body, headers={"content-type": "text/html"})),
        base_url="http://ox.invalid"))
    t = write_snapshot(load_settings()).read_text()
    assert 'id="dev-sw1"' in t
    assert f"Oxidized configs unavailable: {note}" in t
    assert "<h2>Device configs (redacted)</h2>" not in t

def test_snapshot_omits_stale_gateways(clean_env, tmp_path):
    import sqlite3

    from tests.test_web import seed

    db_path = str(tmp_path / "test.db")
    seed(db_path)
    c = sqlite3.connect(db_path)
    c.executemany(
        "INSERT INTO gateways (name, address, status, source, last_seen) "
        "VALUES (?, '192.0.2.254', 'Online', 'opnsense', ?)",
        [("GW_STALE_ONE", __import__("time").time() - 30 * 86400),
         ("GW_FRESH_ONE", __import__("time").time())])
    c.commit(); c.close()
    from patchbay.config import load_settings
    from patchbay.snapshot import write_snapshot

    clean_env.setenv("PATCHBAY_SNAPSHOT_DIR", str(tmp_path / "snaps"))
    t = write_snapshot(load_settings()).read_text()
    assert "GW_FRESH_ONE" in t and "GW_STALE_ONE" not in t


def _mode(p) -> int:
    import stat

    return stat.S_IMODE(p.stat().st_mode)


def test_snapshot_files_are_owner_only_and_delivered_copies_readable(clean_env, tmp_path):
    # explicit modes, whatever the umask: a sync client under another uid
    # reads the delivered copies, nobody else reads the local ones (#204)
    import os

    from tests.test_web import seed

    seed(str(tmp_path / "test.db"))
    from patchbay.config import load_settings
    from patchbay.snapshot import write_snapshot

    snaps, off = tmp_path / "snaps", tmp_path / "offsite"
    clean_env.setenv("PATCHBAY_SNAPSHOT_DIR", str(snaps))
    clean_env.setenv("PATCHBAY_SNAPSHOT_DELIVER_DIR", str(off))
    old = os.umask(0o022)
    try:
        path = write_snapshot(load_settings())
        assert _mode(snaps) == 0o700
        assert _mode(path) == _mode(snaps / "patchbay-latest.html") == 0o600
        # a latest from an earlier release is replaced, not rewritten in place
        (snaps / "patchbay-latest.html").chmod(0o644)
        write_snapshot(load_settings())
        assert _mode(snaps / "patchbay-latest.html") == 0o600
        assert not list(snaps.rglob(".*.part"))
        os.umask(0o077)                                 # as patchbay runs
        path = write_snapshot(load_settings())
    finally:
        os.umask(old)
    assert _mode(off / path.parent.name / path.name) == \
        _mode(off / "patchbay-latest.html") == 0o644


def test_delivery_dir_patchbay_creates_is_readable(clean_env, tmp_path):
    import os

    from tests.test_web import seed

    seed(str(tmp_path / "test.db"))
    from patchbay.config import load_settings
    from patchbay.snapshot import write_snapshot

    clean_env.setenv("PATCHBAY_SNAPSHOT_DIR", str(tmp_path / "snaps"))
    clean_env.setenv("PATCHBAY_SNAPSHOT_DELIVER_DIR", str(tmp_path / "offsite"))
    old = os.umask(0o077)
    try:
        path = write_snapshot(load_settings())
    finally:
        os.umask(old)
    assert _mode(tmp_path / "offsite") == 0o755
    assert _mode(tmp_path / "offsite" / path.parent.name / path.name) == 0o644
    # parents patchbay creates too, so another user can reach the copies
    clean_env.setenv("PATCHBAY_SNAPSHOT_DELIVER_DIR", str(tmp_path / "share" / "a" / "b"))
    os.umask(0o077)
    try:
        write_snapshot(load_settings())
    finally:
        os.umask(old)
    assert {_mode(tmp_path / "share"), _mode(tmp_path / "share" / "a"),
            _mode(tmp_path / "share" / "a" / "b")} == {0o755}


def test_delivery_to_a_share_that_refuses_chmod_still_delivers(clean_env, tmp_path,
                                                                monkeypatch):
    # a CIFS or all_squash NFS mount: the copy isn't ours to chmod
    from pathlib import Path

    from tests.test_web import seed

    seed(str(tmp_path / "test.db"))
    from patchbay.config import load_settings
    from patchbay.snapshot import write_snapshot

    clean_env.setenv("PATCHBAY_SNAPSHOT_DIR", str(tmp_path / "snaps"))
    clean_env.setenv("PATCHBAY_SNAPSHOT_DELIVER_DIR", str(tmp_path / "offsite"))

    def refuse(self, mode, **kw):
        raise PermissionError(1, "Operation not permitted", str(self))

    monkeypatch.setattr(Path, "chmod", refuse)
    path = write_snapshot(load_settings())
    assert (tmp_path / "offsite" / path.parent.name / path.name).exists()
    assert (tmp_path / "offsite" / "patchbay-latest.html").exists()
    assert not list((tmp_path / "offsite").rglob(".*.part"))


def test_failed_snapshot_write_leaves_no_temporary(clean_env, tmp_path, monkeypatch):
    import pytest as _pytest

    from patchbay import snapshot as snap

    d = tmp_path / "snaps"
    d.mkdir()
    (d / "patchbay-latest.html").write_text("previous")
    # another writer's temporary, mid-write: neither touches the other's
    (d / ".patchbay-latest.html.other.part").write_text("theirs")

    def full(src, dst):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(snap.os, "replace", full)
    with _pytest.raises(OSError):
        snap._write_private(d / "patchbay-latest.html", "new")
    assert sorted(p.name for p in d.iterdir()) == [
        ".patchbay-latest.html.other.part", "patchbay-latest.html"]
    assert (d / "patchbay-latest.html").read_text() == "previous"


def test_cli_creates_database_and_snapshots_owner_only(clean_env, tmp_path):
    import os

    from patchbay import cli

    db_path = tmp_path / "data" / "patchbay.db"
    db_path.parent.mkdir()
    clean_env.setenv("PATCHBAY_DB", str(db_path))
    clean_env.setenv("PATCHBAY_SNAPSHOT_DIR", str(tmp_path / "data" / "snapshots"))
    old = os.umask(0o022)
    try:
        assert cli.main(["demo", "--db", str(db_path)]) in (0, None)
        assert os.umask(0o022) == 0o022                # main() restores it
        out = tmp_path / "data" / "export.html"
        assert cli.main(["snapshot", "--out", str(out)]) in (0, None)
    finally:
        os.umask(old)
    assert _mode(db_path) == 0o600
    assert _mode(out) == 0o600
