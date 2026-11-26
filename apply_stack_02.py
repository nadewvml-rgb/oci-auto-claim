import os
import random
import re
import sys
import time
import tempfile
from datetime import datetime, timedelta, timezone
import oci

# =====================================================================
#  CONFIG  (මෙතන විතරක් වෙනස් කරන්න)
# =====================================================================
TARGET_SHAPE = "VM.Standard.A1.Flex"
EXPECTED_REGION = "us-ashburn-1"   # US East (Ashburn)
INSTANCE_DISPLAY_NAME = "ashburn-ampere-a1-vps"
BOOT_VOLUME_GB = 50  # මේ Ubuntu 24.04 ARM image එකට OCI minimum = 50GB (48 reject වෙනවා)
MAX_AUTO_BOOT_GB = 50  # කිසිම විටෙක 50GB ට වඩා නොගන්නවා (Free storage ඉතිරිය ~50GB පමණයි)
FREE_STORAGE_TOTAL_GB = 200  # Always Free: boot + block volumes මුළු ප්‍රමාණය

# --- Tier on/off switches (False කළොත් ඒ step එක skip වෙනවා) ---------
TRY_TIER_1_32GB_8OCPU = True   # 32GB RAM / 8 OCPU  (Trial credits)
TRY_TIER_2_24GB_4OCPU = True   # 24GB RAM / 4 OCPU  (Trial credits)
TRY_TIER_3_12GB_2OCPU = True   # 12GB RAM / 2 OCPU
TRY_TIER_4_6GB_1OCPU = True    #  6GB RAM / 1 OCPU

# --- Availability Domain on/off switches ----------------------------
# (Region එකේ AD ගාන අඩු නම්, නැති AD ඉබේම ignore වෙනවා)
TRY_AD1 = True
TRY_AD2 = True
TRY_AD3 = True

# --- Trial credits cutoff (Sri Lanka time) --------------------------
# True නම්: TRIAL_CUTOFF වෙලාවෙන් පස්සේ Tier 1 සහ Tier 2 skip වෙනවා.
SKIP_TRIAL_TIERS_AFTER_CUTOFF = True
SL_TZ = timezone(timedelta(hours=5, minutes=30), "SLT")
TRIAL_CUTOFF = datetime(2026, 11, 29, 0, 0, 0, tzinfo=SL_TZ)  # 29 Nov 00:00 (උදේ)

# --- Speed / timing -------------------------------------------------
RUN_TIME_BUDGET_SECONDS = 2400  # විනාඩි 40ක් (Workflow timeout 50 min ට වඩා අඩුයි)
# Account එකට හානි නොවෙන්න "ඉවසීමෙන්" (gentle) වේග සැකසුම්:
CALL_DELAY_SECONDS = 10         # launch call දෙකක් අතර (+ random jitter 0-5s)
ROUND_DELAY_SECONDS = 60        # Tier/AD වටයක් ඉවර වුණාම විරාමය (+ jitter 0-10s)
RATE_LIMIT_BACKOFF_SECONDS = 30  # 429 ආවොත් පළමු wait එක (ඊළඟට දෙගුණ, max 300s)
MAX_429_PER_RUN = 0             # 0 = 429 ආවත් කිසිවිටෙක නතර නොවී ඉවසීමෙන් බලා ඉඳලා ආයේ try
STAGGER_START_SECONDS = 40      # Runner N පටන් ගන්නේ (N-1)*40s පස්සේ (එකවර calls වළක්වන්න)
CHECK_INTERVAL_SECONDS = 20     # "instance හැදුණාද" බලන අවම පරතරය

# Runner number (workflow matrix එකෙන් එනවා: 1,2,3,4)
RUNNER_ID = int(os.environ.get("RUNNER_ID", "1") or "1")

TIERS = [
    {"key": "T1", "label": "32GB / 8 OCPU", "ocpus": 8.0, "mem": 32.0,
     "enabled": TRY_TIER_1_32GB_8OCPU, "trial_only": True},
    {"key": "T2", "label": "24GB / 4 OCPU", "ocpus": 4.0, "mem": 24.0,
     "enabled": TRY_TIER_2_24GB_4OCPU, "trial_only": True},
    {"key": "T3", "label": "12GB / 2 OCPU", "ocpus": 2.0, "mem": 12.0,
     "enabled": TRY_TIER_3_12GB_2OCPU, "trial_only": False},
    {"key": "T4", "label": "6GB / 1 OCPU", "ocpus": 1.0, "mem": 6.0,
     "enabled": TRY_TIER_4_6GB_1OCPU, "trial_only": False},
]
AD_FLAGS = {1: TRY_AD1, 2: TRY_AD2, 3: TRY_AD3}
# =====================================================================


def redact_sensitive(text: str) -> str:
    """Public repo logs වලට OCID හෝ IP ලිපින යාම වළක්වයි."""
    if not text:
        return ""
    text = re.sub(r"ocid1\.[a-zA-Z0-9._-]+", "[REDACTED_OCID]", text)
    text = re.sub(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", "[REDACTED_IP]", text)
    return text


def patient(fn, *args, **kwargs):
    """429 ආවොත් jitter සහිත exponential backoff එක්ක බලා ඉඳලා ආයේ try (setup calls සඳහා)."""
    wait = RATE_LIMIT_BACKOFF_SECONDS
    for _ in range(8):
        try:
            return fn(*args, **kwargs)
        except oci.exceptions.ServiceError as e:
            if e.status != 429 and e.code != "TooManyRequests":
                raise
            w = random.uniform(wait / 2, wait)
            print(f"  (setup) 429 -> {w:.0f}s ඉඳිමු")
            time.sleep(w)
            wait = min(wait * 2, 300)
    return fn(*args, **kwargs)


def now_sl() -> datetime:
    return datetime.now(SL_TZ)


def fmt_sl(dt: datetime) -> str:
    return dt.astimezone(SL_TZ).strftime("%Y-%m-%d %H:%M:%S")


def format_duration(start_dt, end_dt=None) -> str:
    if not start_dt:
        return "N/A"
    end_dt = end_dt or datetime.now(timezone.utc)
    if start_dt.tzinfo is None:
        start_dt = start_dt.replace(tzinfo=timezone.utc)
    if end_dt.tzinfo is None:
        end_dt = end_dt.replace(tzinfo=timezone.utc)
    seconds = max(0, int((end_dt - start_dt).total_seconds()))
    mins, secs = divmod(seconds, 60)
    hrs, mins = divmod(mins, 60)
    if hrs > 0:
        return f"{hrs}h {mins}m {secs}s"
    return f"{mins}m {secs}s"


def write_summary(lines: list[str]) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    content = "\n".join(lines) + "\n"
    print("\n" + content)
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(content)


def active_tiers(dead: set) -> list:
    """දැන් try කළ යුතු Tier ලැයිස්තුව (flags + cutoff + dead tiers අනුව)."""
    cutoff_passed = SKIP_TRIAL_TIERS_AFTER_CUTOFF and now_sl() >= TRIAL_CUTOFF
    result = []
    for t in TIERS:
        if not t["enabled"]:
            continue
        if t["trial_only"] and cutoff_passed:
            continue
        if t["key"] in dead:
            continue
        result.append(t)
    return result


def number_ads(ads: list) -> list:
    """AD නමේ අගට ඇති අංකයෙන් (උදා: 'XXXX:US-ASHBURN-AD-2' -> 2) AD1/AD2/AD3 හඳුනාගනී."""
    out = []
    for ad in ads:
        m = re.search(r"AD-(\d+)$", ad.name or "")
        out.append((int(m.group(1)) if m else None, ad))
    if any(n is None for n, _ in out):  # නමෙන් අංකය ගන්න බැරි නම් list order
        out = [(i, ad) for i, (_, ad) in enumerate(out, 1)]
    return sorted(out, key=lambda x: x[0])


def ordered_ads(ads: list) -> list:
    """AD flags අනුව පෙරලා, Runner අනුව පටන් ගන්න AD එක මාරු කරයි
    (runners 4ක් එකම AD එකට එකවර නොගහන්න)."""
    selected = [(i, ad) for i, ad in number_ads(ads) if AD_FLAGS.get(i, True)]
    if not selected:
        return []
    off = (RUNNER_ID - 1) % len(selected)
    return selected[off:] + selected[:off]


def ensure_public_subnet(network_client, compartment_id: str) -> tuple:
    """දැනට ඇති Public Subnet එක සොයාගනී; නොමැති නම් නව VCN + IGW + Public Subnet එකක් ස්වයංක්‍රීයව සාදයි."""

    def find_existing():
        for s in network_client.list_subnets(compartment_id=compartment_id).data:
            if s.lifecycle_state == "AVAILABLE" and not s.prohibit_public_ip_on_vnic:
                return s
        return None

    found = find_existing()
    if found:
        return found, f"Existing subnet (`{found.display_name}`)"

    # Runners කිහිපයක් එකවර VCN හදන එක වළක්වන්න: Runner 1 හදනකල් අනිත් ඒවා ඉන්නවා.
    if RUNNER_ID != 1:
        print("No subnet yet - waiting for runner 1 to create network...")
        time.sleep(25)
        found = find_existing()
        if found:
            return found, f"Existing subnet (`{found.display_name}`)"

    subnets = network_client.list_subnets(compartment_id=compartment_id).data

    vcns = [
        v for v in network_client.list_vcns(compartment_id=compartment_id).data
        if v.lifecycle_state == "AVAILABLE"
    ]
    if vcns:
        vcn = vcns[0]
        vcn_note = f"existing VCN `{vcn.display_name}`"
    else:
        print("Creating VCN...")
        vcn = network_client.create_vcn(
            oci.core.models.CreateVcnDetails(
                cidr_block="10.0.0.0/16",
                compartment_id=compartment_id,
                display_name="ash-a1-vcn",
            )
        ).data
        vcn = oci.wait_until(
            network_client,
            network_client.get_vcn(vcn.id),
            "lifecycle_state",
            "AVAILABLE",
        ).data
        vcn_note = "newly created VCN"

    igws = [
        g for g in network_client.list_internet_gateways(
            compartment_id=compartment_id, vcn_id=vcn.id
        ).data
        if g.lifecycle_state == "AVAILABLE"
    ]
    if igws:
        igw = igws[0]
    else:
        print("Creating Internet Gateway...")
        igw = network_client.create_internet_gateway(
            oci.core.models.CreateInternetGatewayDetails(
                compartment_id=compartment_id,
                display_name="ash-a1-igw",
                is_enabled=True,
                vcn_id=vcn.id,
            )
        ).data
        igw = oci.wait_until(
            network_client,
            network_client.get_internet_gateway(igw.id),
            "lifecycle_state",
            "AVAILABLE",
        ).data

    rt = network_client.get_route_table(vcn.default_route_table_id).data
    has_default_route = any(
        r.destination == "0.0.0.0/0" for r in (rt.route_rules or [])
    )
    if not has_default_route:
        print("Adding 0.0.0.0/0 internet route...")
        rules = list(rt.route_rules or [])
        rules.append(
            oci.core.models.RouteRule(
                destination="0.0.0.0/0",
                destination_type="CIDR_BLOCK",
                network_entity_id=igw.id,
            )
        )
        network_client.update_route_table(
            rt_id=vcn.default_route_table_id,
            update_route_table_details=oci.core.models.UpdateRouteTableDetails(
                route_rules=rules
            ),
        )

    existing_cidrs = {s.cidr_block for s in subnets if s.vcn_id == vcn.id}
    vcn_prefix = ".".join(vcn.cidr_block.split(".")[:2])
    subnet_cidr = None
    for octet in range(0, 255):
        candidate = f"{vcn_prefix}.{octet}.0/24"
        if candidate not in existing_cidrs:
            subnet_cidr = candidate
            break
    if not subnet_cidr:
        raise RuntimeError("Existing VCN තුළ හිස් /24 CIDR පරාසයක් සොයාගත නොහැකි විය.")

    print("Creating Public Subnet...")
    subnet = network_client.create_subnet(
        oci.core.models.CreateSubnetDetails(
            cidr_block=subnet_cidr,
            compartment_id=compartment_id,
            display_name="ash-public-subnet",
            vcn_id=vcn.id,
            route_table_id=vcn.default_route_table_id,
            security_list_ids=[vcn.default_security_list_id],
            prohibit_public_ip_on_vnic=False,
        )
    ).data
    subnet = oci.wait_until(
        network_client,
        network_client.get_subnet(subnet.id),
        "lifecycle_state",
        "AVAILABLE",
    ).data
    return subnet, f"Auto-created public subnet in {vcn_note}"


def find_ubuntu_2404_arm_image(compute_client, compartment_id: str):
    """VM.Standard.A1.Flex සඳහා ගැළපෙන අලුත්ම Standard Canonical Ubuntu 24.04 (ARM / aarch64) Image එක තෝරාගනී."""
    images = compute_client.list_images(
        compartment_id=compartment_id,
        operating_system="Canonical Ubuntu",
        operating_system_version="24.04",
        shape=TARGET_SHAPE,
        sort_by="TIMECREATED",
        sort_order="DESC",
    ).data
    if not images:
        raise RuntimeError(
            f"{TARGET_SHAPE} සඳහා Canonical Ubuntu 24.04 (ARM / aarch64) Image එකක් සොයාගත නොහැකි විය."
        )

    for img in images:
        name = (img.display_name or "").lower()
        if "aarch64" in name and "minimal" not in name and "gpu" not in name:
            return img

    for img in images:
        name = (img.display_name or "").lower()
        if "minimal" not in name and "gpu" not in name:
            return img

    return images[0]


def used_storage_gb(blockstorage_client, ads: list, compartment_id: str):
    """දැනට ඇති boot + block volumes වල මුළු GB (TERMINATED නොවන ඒවා). කියවීමට පමණයි."""
    inactive = ("TERMINATED", "TERMINATING")
    total = 0
    for ad in ads:
        bvs = oci.pagination.list_call_get_all_results(
            blockstorage_client.list_boot_volumes,
            availability_domain=ad.name,
            compartment_id=compartment_id,
        ).data
        total += sum(int(bv.size_in_gbs or 0) for bv in bvs if bv.lifecycle_state not in inactive)
    vols = oci.pagination.list_call_get_all_results(
        blockstorage_client.list_volumes, compartment_id=compartment_id
    ).data
    total += sum(int(v.size_in_gbs or 0) for v in vols if v.lifecycle_state not in inactive)
    return total


def get_active_target_instances(compute_client, compartment_id: str) -> list:
    instances = compute_client.list_instances(compartment_id=compartment_id).data
    return [
        inst for inst in instances
        if inst.lifecycle_state not in ("TERMINATED", "TERMINATING")
        and inst.shape == TARGET_SHAPE
    ]


def try_launch(compute_client, tier, ad, compartment_id, subnet, image, ssh_public_key, boot_gb):
    """එක launch උත්සාහයක්. (status, detail) ආපසු දෙයි.
    status: success | capacity | ratelimit | limit | invalid | transient | fatal
    """
    launch_details = oci.core.models.LaunchInstanceDetails(
        availability_domain=ad.name,
        compartment_id=compartment_id,
        display_name=INSTANCE_DISPLAY_NAME,
        shape=TARGET_SHAPE,
        shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(
            ocpus=tier["ocpus"],
            memory_in_gbs=tier["mem"],
        ),
        source_details=oci.core.models.InstanceSourceViaImageDetails(
            source_type="image",
            image_id=image.id,
            boot_volume_size_in_gbs=boot_gb,
        ),
        create_vnic_details=oci.core.models.CreateVnicDetails(
            subnet_id=subnet.id,
            assign_public_ip=True,
        ),
        metadata={"ssh_authorized_keys": ssh_public_key},
    )
    try:
        resp = compute_client.launch_instance(launch_instance_details=launch_details)
        return "success", resp.data
    except oci.exceptions.ServiceError as e:
        msg = str(e.message or "")
        low = msg.lower()
        if "out of host capacity" in low or "out of capacity" in low:
            return "capacity", msg
        if e.status == 429 or e.code == "TooManyRequests":
            return "ratelimit", msg
        if e.code == "LimitExceeded":
            return "limit", msg
        if e.status in (401, 403, 404):
            return "fatal", f"HTTP {e.status} ({e.code}): {redact_sensitive(msg)[:160]}"
        if e.status == 400:
            return "invalid", f"({e.code}) {redact_sensitive(msg)[:300]}"
        return "transient", f"HTTP {e.status} ({e.code}): {redact_sensitive(msg)[:160]}"
    except Exception as e:  # network timeouts etc.
        return "transient", f"{type(e).__name__}: {redact_sensitive(str(e))[:160]}"


def main():
    required_vars = [
        "OCI_USER_OCID",
        "OCI_FINGERPRINT",
        "OCI_TENANCY_OCID",
        "OCI_REGION",
        "OCI_PRIVATE_KEY",
        "SSH_PUBLIC_KEY",
    ]
    missing = [v for v in required_vars if not os.environ.get(v)]
    if missing:
        write_summary([
            "## Missing GitHub Secrets",
            f"- අඩු Secrets: `{', '.join(missing)}`",
        ])
        sys.exit(1)

    ssh_public_key = os.environ["SSH_PUBLIC_KEY"].strip()
    if "PRIVATE KEY" in ssh_public_key:
        write_summary([
            "## SSH Key Error",
            "- `SSH_PUBLIC_KEY` තුළ වැරදීමකින් Private Key එකක් ඇතුළත් කර ඇත! කරුණාකර `.pub` ගොනුවේ ඇති Public Key එක (`ssh-ed25519 ...`) පමණක් දමන්න.",
        ])
        sys.exit(1)
    if not ssh_public_key.startswith(("ssh-", "ecdsa-", "sk-")):
        write_summary([
            "## SSH Key Error",
            "- `SSH_PUBLIC_KEY` අගය `ssh-ed25519` හෝ `ssh-rsa` ලෙස ආරම්භ විය යුතුය.",
        ])
        sys.exit(1)

    key_content = os.environ["OCI_PRIVATE_KEY"].strip()
    key_fd, key_path = tempfile.mkstemp(prefix="oci_key_", suffix=".pem")
    run_start = datetime.now(timezone.utc)
    deadline = time.monotonic() + RUN_TIME_BUDGET_SECONDS

    try:
        with os.fdopen(key_fd, "w", encoding="utf-8") as f:
            f.write(key_content + "\n")
        os.chmod(key_path, 0o600)

        config = {
            "user": os.environ["OCI_USER_OCID"].strip(),
            "fingerprint": os.environ["OCI_FINGERPRINT"].strip(),
            "tenancy": os.environ["OCI_TENANCY_OCID"].strip(),
            "region": os.environ["OCI_REGION"].strip(),
            "key_file": key_path,
        }
        oci.config.validate_config(config)

        if config["region"] != EXPECTED_REGION:
            write_summary([
                "## Region Mismatch",
                f"- `OCI_REGION` secret = `{config['region']}`, නමුත් script එක බලාපොරොත්තු වන්නේ `{EXPECTED_REGION}` (US Ashburn).",
                f"- GitHub Secrets තුළ `OCI_REGION` අගය `{EXPECTED_REGION}` ලෙස වෙනස් කරන්න. (වැරදි region එකකට calls යන එක වළක්වන්න මේ run එක නතර කළා.)",
            ])
            sys.exit(1)

        compartment_id = config["tenancy"]
        client_kwargs = {"timeout": (5, 30), "retry_strategy": oci.retry.NoneRetryStrategy()}
        compute_client = oci.core.ComputeClient(config, **client_kwargs)
        network_client = oci.core.VirtualNetworkClient(config, **client_kwargs)
        blockstorage_client = oci.core.BlockstorageClient(config, **client_kwargs)
        identity_client = oci.identity.IdentityClient(config, **client_kwargs)

        if RUNNER_ID > 1:
            stagger = (RUNNER_ID - 1) * STAGGER_START_SECONDS
            print(f"Runner {RUNNER_ID}: {stagger}s ඉඳලා පටන් ගන්නවා (එකවර API calls වළක්වන්න)")
            time.sleep(stagger)

        cutoff_passed = SKIP_TRIAL_TIERS_AFTER_CUTOFF and now_sl() >= TRIAL_CUTOFF
        plan_tiers = active_tiers(set())

        summary = [
            f"## OCI Ampere A1 Auto-Launch Status (Runner {RUNNER_ID})",
            f"- **Region:** `{config['region']}` | **Shape:** `{TARGET_SHAPE}` | **Boot Volume:** `{BOOT_VOLUME_GB} GB`",
            f"- **Started (Sri Lanka time):** `{fmt_sl(run_start)}`",
            f"- **Trial cutoff (SL time):** `{fmt_sl(TRIAL_CUTOFF)}` -> "
            f"{'**passed - Tier 1 & 2 skipped**' if cutoff_passed else 'not yet reached'}",
            f"- **Tiers this run:** {', '.join('`' + t['label'] + '`' for t in plan_tiers) or 'NONE'}",
            "",
        ]

        # 1. දැනටමත් A1 සර්වර් එකක් හැදිලා තියෙනවදැයි පරීක්ෂා කිරීම
        existing = patient(get_active_target_instances, compute_client, compartment_id)
        if existing:
            summary.append("### Ampere A1 Instance Already Active!")
            summary.append("| Name | Shape | Specs | State | Uptime |")
            summary.append("|---|---|---|---|---|")
            for inst in existing:
                uptime = format_duration(inst.time_created)
                sc = getattr(inst, "shape_config", None)
                specs = (
                    f"{sc.ocpus:g} OCPU / {sc.memory_in_gbs:g} GB"
                    if sc and sc.ocpus and sc.memory_in_gbs
                    else "N/A"
                )
                summary.append(
                    f"| `{inst.display_name}` | `{inst.shape}` | `{specs}` | **{inst.lifecycle_state}** | `{uptime}` |"
                )
            summary.append("")
            summary.append(
                "> Ampere A1 සර්වර් එක සාර්ථකව සෑදී ඇත! තවදුරටත් උත්සාහ නොකර නතර වේ. "
                "දැන් GitHub Actions Workflow එක Disable කරන්න."
            )
            write_summary(summary)
            return

        if not plan_tiers:
            summary.append("> සියලු Tier skip කර ඇත (flags / cutoff). උත්සාහ කිරීමට කිසිවක් නැත.")
            write_summary(summary)
            return

        # 2. Availability Domains, Subnet, Ubuntu 24.04 ARM Image
        ads = patient(identity_client.list_availability_domains, compartment_id=compartment_id).data
        if not ads:
            raise RuntimeError("Availability Domains කිසිවක් සොයාගත නොහැකි විය.")
        if not ordered_ads(ads):
            raise RuntimeError("TRY_AD1/2/3 flags අනුව try කළ හැකි AD එකක් නැත.")

        # Free storage guard: දැනට පාවිච්චි කරන GB + අලුත් boot volume > 200GB නම් කිසිවක් try නොකරයි
        try:
            used_gb = patient(used_storage_gb, blockstorage_client, ads, compartment_id)
        except oci.exceptions.ServiceError as e:
            used_gb = None
            print(f"Storage check skipped (HTTP {e.status}).")
        if used_gb is not None:
            free_left = FREE_STORAGE_TOTAL_GB - used_gb
            summary.append(
                f"- **Storage:** used `{used_gb} GB` of `{FREE_STORAGE_TOTAL_GB} GB` free -> `{free_left} GB` left "
                f"(new boot volume `{BOOT_VOLUME_GB} GB`)"
            )
            if BOOT_VOLUME_GB > free_left:
                summary.append("")
                summary.append(
                    f"> Free storage ඉතිරිය `{free_left} GB` පමණයි, නමුත් `{BOOT_VOLUME_GB} GB` ඕන. "
                    "Account එකට අමතර ගාස්තු නොවෙන්න කිසිම Instance එකක් try කළේ නෑ."
                )
                write_summary(summary)
                sys.exit(1)

        subnet, subnet_note = patient(ensure_public_subnet, network_client, compartment_id)
        image = patient(find_ubuntu_2404_arm_image, compute_client, compartment_id)

        summary.extend([
            f"- **Network:** {subnet_note}",
            f"- **OS Image:** `{image.display_name}`",
            "- **ADs found:** " + ", ".join(f"AD{n} = `{a.name}`" for n, a in number_ads(ads)),
            "",
        ])

        created = None
        created_tier = None
        created_ad = None
        fatal_msg = None
        dead_tiers = {}      # key -> reason
        stats = {}           # (tier_label, ad_label) -> counters
        rounds = 0
        total_calls = 0
        backoff = RATE_LIMIT_BACKOFF_SECONDS
        boot_gb = BOOT_VOLUME_GB
        rate_limited = 0
        gentle_stop = False
        last_check = 0.0

        def stat(tier, ad_label):
            return stats.setdefault(
                (tier["label"], ad_label),
                {"tries": 0, "capacity": 0, "other": 0},
            )

        while created is None and fatal_msg is None and not gentle_stop and time.monotonic() < deadline:
            tiers_now = active_tiers(set(dead_tiers))
            if not tiers_now:
                break
            rounds += 1
            print(f"=== Round {rounds} | {fmt_sl(now_sl())} SLT | tiers: "
                  f"{', '.join(t['key'] for t in tiers_now)} ===")

            for tier in tiers_now:
                if created or fatal_msg or gentle_stop or time.monotonic() >= deadline:
                    break

                # වෙනත් Runner එකක් දැනටමත් හදා ඇත්නම් නවතින්න
                if time.monotonic() - last_check >= CHECK_INTERVAL_SECONDS:
                    last_check = time.monotonic()
                    try:
                        if get_active_target_instances(compute_client, compartment_id):
                            print("Another runner already created an instance. Stopping.")
                            created = "OTHER_RUNNER"
                            break
                    except oci.exceptions.ServiceError:
                        pass

                for ad_idx, ad in ordered_ads(ads):
                    if gentle_stop or time.monotonic() >= deadline:
                        break
                    ad_label = f"AD{ad_idx}"
                    st = stat(tier, ad_label)
                    st["tries"] += 1
                    total_calls += 1
                    print(f"[R{rounds}] {tier['label']} in {ad_label} ...")

                    status, detail = try_launch(
                        compute_client, tier, ad, compartment_id, subnet, image, ssh_public_key, boot_gb
                    )

                    # Boot volume size වැරදි නම්, OCI කියන minimum එකට auto-adjust වී එකවරක් නැවත try
                    if status == "invalid":
                        m_size = re.search(r"greater than or equal to (\d+)\s*GB", detail)
                        if m_size and boot_gb < int(m_size.group(1)) <= MAX_AUTO_BOOT_GB:
                            boot_gb = int(m_size.group(1))
                            print(f"  -> Boot volume min = {boot_gb}GB. {boot_gb}GB වලින් නැවත try")
                            status, detail = try_launch(
                                compute_client, tier, ad, compartment_id, subnet, image, ssh_public_key, boot_gb
                            )

                    if status == "success":
                        created, created_tier, created_ad = detail, tier, ad_label
                        print(f"SUCCESS! {tier['label']} in {ad_label} -> {detail.lifecycle_state}")
                        break
                    elif status == "capacity":
                        st["capacity"] += 1
                        backoff = RATE_LIMIT_BACKOFF_SECONDS  # call එක සාමාන්‍යයෙන් වැඩ කළා
                        print("  -> Out of host capacity")
                    elif status == "ratelimit":
                        st["other"] += 1
                        rate_limited += 1
                        wait = random.uniform(backoff / 2, backoff)  # equal jitter
                        print(f"  -> 429 TooManyRequests (#{rate_limited}): {wait:.0f}s ඉඳිමු")
                        if MAX_429_PER_RUN and rate_limited >= MAX_429_PER_RUN:
                            gentle_stop = True
                            break
                        time.sleep(min(wait, max(0, deadline - time.monotonic())))
                        backoff = min(backoff * 2, 300)
                    elif status == "limit":
                        st["other"] += 1
                        reason = f"LimitExceeded ({redact_sensitive(detail)[:100]})"
                        print(f"  -> {reason} -> මේ run එකේ {tier['label']} skip")
                        dead_tiers[tier["key"]] = reason
                        break  # මේ Tier එකේ අනිත් AD වලත් එකම limit එකයි
                    elif status == "invalid":
                        st["other"] += 1
                        reason = f"Invalid request {detail}"
                        print(f"  -> {reason} -> මේ run එකේ {tier['label']} skip")
                        dead_tiers[tier["key"]] = reason
                        break
                    elif status == "fatal":
                        fatal_msg = detail
                        print(f"  -> FATAL {detail}")
                        break
                    else:  # transient
                        st["other"] += 1
                        print(f"  -> transient error: {detail}")

                    time.sleep(CALL_DELAY_SECONDS + random.random() * 2)

            if created is None and fatal_msg is None and not gentle_stop and time.monotonic() < deadline:
                time.sleep(min(ROUND_DELAY_SECONDS + random.random() * 10, max(0, deadline - time.monotonic())))

        # ---- Final summary ----
        summary.append("### Attempts (this run)")
        summary.append("| Tier | AD | Tries | Out of capacity | Other |")
        summary.append("|---|---|---|---|---|")
        for (tier_label, ad_label), s in stats.items():
            summary.append(
                f"| `{tier_label}` | `{ad_label}` | {s['tries']} | {s['capacity']} | {s['other']} |"
            )
        if dead_tiers:
            summary.append("")
            summary.append("**Skipped during run:** " + "; ".join(
                f"`{k}` - {v}" for k, v in dead_tiers.items()
            ))
        summary.append("")
        summary.append(f"- **Boot volume used:** `{boot_gb} GB`")
        summary.append(
            f"- **Rounds:** `{rounds}` | **Launch calls:** `{total_calls}` | "
            f"**Run Duration:** `{format_duration(run_start)}`"
        )
        summary.append("")

        if fatal_msg:
            summary.append(f"> **Fatal error:** {fatal_msg}")
            write_summary(summary)
            sys.exit(1)

        if created == "OTHER_RUNNER":
            summary.append("> වෙනත් Runner එකක් Instance එක සාදා ඇත. මේ Runner එක නතර විය.")
        elif created:
            summary.append(
                f"> **සුභ පැතුම්!** `{created.display_name}` (`{TARGET_SHAPE}` - "
                f"`{created_tier['label']}` | `{created_ad}`) සාර්ථකව නිර්මාණය වෙමින් පවතී! "
                f"දැන් Workflow එක Disable කර Oracle Console එකෙන් Public IP එක ලබාගන්න."
            )
        elif gentle_stop:
            summary.append(
                "> OCI API එකෙන් නැවත නැවත 429 (rate limit) ආ නිසා Account එකට හානි නොවෙන්න මේ run එක ශාන්තව නතර කළා. "
                "විනාඩි කිහිපයකින් පස්සේ ඊළඟ run එක දාන්න."
            )
        else:
            summary.append("> මේ run එකේදී ඉඩක් නොලැබුණි. ඊළඟ run එකේදී Tier 1 සිට නැවත උත්සාහ කරයි.")

        write_summary(summary)

    except oci.exceptions.ServiceError as e:
        write_summary([
            "## OCI API Error",
            f"- **Operation:** `{getattr(e, 'operation_name', 'N/A')}`",
            f"- **HTTP Status:** `{e.status}`",
            f"- **Code:** `{e.code}`",
            f"- **Message:** {redact_sensitive(str(e.message))}",
        ])
        if e.status in (400, 401, 403, 404):
            sys.exit(1)
    except RuntimeError as e:
        write_summary([
            "## Setup Notice",
            f"- {redact_sensitive(str(e))}",
        ])
        sys.exit(1)
    finally:
        if os.path.exists(key_path):
            os.remove(key_path)


if __name__ == "__main__":
    main()
