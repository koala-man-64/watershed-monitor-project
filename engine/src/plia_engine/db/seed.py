"""Idempotent reference data: EPA vocabulary, roles, and the PLIA program's registries.

Characteristic names, sample fractions, unit codes and location types are copied from EPA's WQX
domain lists (https://cdx.epa.gov/wqx/download/DomainValues/), so an EPA submission needs no
renaming. Phosphorus is one characteristic with two fractions, not two characteristics.

Existing rows are never overwritten, so surveyed coordinates or other curated edits survive a
reseed.
"""

from __future__ import annotations

import uuid
from typing import Any, NamedTuple, TypeVar

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import (
    AppUser,
    Base,
    Characteristic,
    LocationAlias,
    Method,
    MonitoringLocation,
    Organization,
    OrgMembership,
    Project,
    Role,
    Threshold,
    Unit,
    VocabAlias,
    Waterbody,
)

ModelT = TypeVar("ModelT", bound=Base)

PLIA = "PLIA"
PROJECT_IDENTIFIER = "PLIA-CONSENT-JUDGMENT"
LAKE_ALIAS = "Platte Lake"

PROGRAM_ADMIN = "program_admin"
ORG_ADMIN = "org_admin"
STEWARD = "steward"
VIEWER = "viewer"

ROLES = {
    PROGRAM_ADMIN: "Approves and publishes batches, corrects published results, runs registries.",
    ORG_ADMIN: "Writes within its own organization and manages its users. Cannot publish.",
    STEWARD: "Enters and uploads data for its own organization. Cannot publish.",
    VIEWER: "Reads its organization's unpublished data. Cannot write.",
}

UNITS = {
    "ug/L": "Micrograms per liter",
    "mg/L": "Milligrams per liter",
    "deg F": "Degrees Fahrenheit",
    "ft": "Feet",
    "uS/cm": "Microsiemens per centimeter",
    "mV": "Millivolts",
    "None": "Dimensionless; pH standard units",
}

PHOSPHORUS = "Phosphorus"
#: (characteristic name, sample fraction) -> group. Nitrate has no fraction because the workbook
#: does not state one; WQX requires it, so PLIA must supply it before an EPA submission.
CHARACTERISTICS = {
    (PHOSPHORUS, "Total"): "chemical",
    (PHOSPHORUS, "Dissolved"): "chemical",
    ("Nitrate", None): "chemical",
    ("Dissolved oxygen (DO)", None): "chemical",
    ("pH", None): "chemical",
    ("Conductivity", None): "physical",
    ("Oxidation reduction potential (ORP)", None): "physical",
    ("Temperature, water", None): "physical",
    ("Depth, Secchi disk depth", None): "physical",
    ("Chlorophyll a", None): "biological",
}

VOLUME_WEIGHTED_TP_METHOD = "TP-VOLWT"
#: The workbook does not name laboratory procedures, so these identify PLIA program methods and
#: make no claim about an EPA or Standard Methods number.
METHODS = {
    "TP-LAB": "Total phosphorus, PLIA program laboratory method",
    VOLUME_WEIGHTED_TP_METHOD: (
        "Lake total phosphorus, volume-weighted mean calculated from surface, mid (7.5-60 ft) "
        "and bottom (75-90 ft) samples"
    ),
    "TDP-LAB": "Total dissolved phosphorus, PLIA program laboratory method",
    "NO3-LAB": "Nitrate, PLIA program laboratory method",
    "CHLA-LAB": "Chlorophyll a, PLIA program laboratory method",
    "SECCHI": "Secchi disk transparency, field reading",
    "SONDE": "Multiparameter probe, field reading",
}

_TP = (PHOSPHORUS, "Total")


class _Mapping(NamedTuple):
    characteristic: tuple[str, str | None]
    unit: str
    method: str


#: Source term (the contract's parameter or field name) -> canonical vocabulary.
CROSSWALK = {
    "vol_wt_tp": _Mapping(_TP, "ug/L", VOLUME_WEIGHTED_TP_METHOD),
    "sur_tp": _Mapping(_TP, "ug/L", "TP-LAB"),
    "mid_tp": _Mapping(_TP, "ug/L", "TP-LAB"),
    "bot_tp": _Mapping(_TP, "ug/L", "TP-LAB"),
    "tp_ug_l": _Mapping(_TP, "ug/L", "TP-LAB"),
    "tdp": _Mapping((PHOSPHORUS, "Dissolved"), "ug/L", "TDP-LAB"),
    "no3": _Mapping(("Nitrate", None), "ug/L", "NO3-LAB"),
    "chl": _Mapping(("Chlorophyll a", None), "ug/L", "CHLA-LAB"),
    "secchi_ft": _Mapping(("Depth, Secchi disk depth", None), "ft", "SECCHI"),
    "temp_f": _Mapping(("Temperature, water", None), "deg F", "SONDE"),
    "do_mg_l": _Mapping(("Dissolved oxygen (DO)", None), "mg/L", "SONDE"),
    "orp_mv": _Mapping(("Oxidation reduction potential (ORP)", None), "mV", "SONDE"),
    "cond_us_cm": _Mapping(("Conductivity", None), "uS/cm", "SONDE"),
    "ph": _Mapping(("pH", None), "None", "SONDE"),
}

LAKE_SLUG = "platte-lake"
RIVER_SLUG = "platte-river"
#: Both waterbodies are in HUC8 04060104 (Betsie-Platte), per USGS site 04126740.
_HUC8 = "04060104"
WATERBODIES = {LAKE_SLUG: ("Platte Lake", "lake"), RIVER_SLUG: ("Platte River", "stream")}

CONSENT_JUDGMENT_LIMIT_UG_L = 8.0
CONSENT_JUDGMENT_TARGET_PCT = 95.0
#: The baker recognizes the Consent Judgment limit by this prefix.
CONSENT_JUDGMENT = "Consent Judgment"
_CONSENT_JUDGMENT_BASIS = (
    f"{CONSENT_JUDGMENT} (Ingham County Circuit Court, March 10, 2000): volume-weighted total "
    "phosphorus in Big Platte Lake must not exceed 8.0 ug/L more than 5% of the time"
)


#: What a stream station samples. Only the main river has an upstream-to-downstream order.
MAIN_RIVER = "main river"
NORTH_BRANCH = "North Branch"
TRIBUTARY = "tributary"


class _Station(NamedTuple):
    identifier: str
    name: str
    aliases: tuple[str, ...]  # the first one is the station's key in the extracted data
    slug: str = RIVER_SLUG
    reach: str | None = None
    short_name: str | None = None  # for charts, where the data's key reads badly on its own
    latitude: float | None = None
    longitude: float | None = None

    @property
    def site(self) -> str:
        return self.aliases[0]

    @property
    def label(self) -> str:
        return self.short_name or self.site


#: The lake station plus the workbook's 15 Stream Chemistry columns, in the order the portal lists
#: them: the main river downstream with its tributaries, then the North Branch. Only the USGS gauge
#: has published coordinates; the rest stay null until surveyed. ``stations`` adds the unsurveyed
#: positions the workbook types in.
STATIONS = (
    _Station(
        "PLIA-LAKE",
        "Platte Lake",
        (LAKE_ALIAS, "Big Platte Lake", "Lake", "Platte Lake (Big Platte)"),
        LAKE_SLUG,
    ),
    _Station(
        "PLIA-M665",
        "M-665 (Ransom Lake outlet)",
        ("M 665", "M-665", "M665", "Lake Ann Rd"),
        reach=MAIN_RIVER,
    ),
    _Station(
        "PLIA-REYNOLDS",
        "Reynolds Road (Lake Ann outlet)",
        ("Reynolds", "Reynolds Rd"),
        reach=MAIN_RIVER,
    ),
    _Station(
        "PLIA-BURNTMILL",
        "Burnt Mill Road (Bronson Lake outlet)",
        ("Burnt Mill", "Burnt Mill Rd"),
        reach=MAIN_RIVER,
    ),
    _Station("PLIA-STONE", "Stone Bridge", ("Stone",), reach=MAIN_RIVER),
    _Station("PLIA-VETS", "Vet's Park", ("Vet's", "Vets", "Vet's Park"), reach=MAIN_RIVER),
    _Station("PLIA-HAZE", "Haze Road", ("Haze",), reach=MAIN_RIVER),
    _Station("PLIA-CARTER", "Carter Creek", ("Carter",), reach=TRIBUTARY),
    _Station("PLIA-PIONEER", "Pioneer Road", ("Pioneer",), reach=MAIN_RIVER),
    _Station(
        "PLIA-USGS",
        "Platte River at Honor (USGS 04126740)",
        ("USGS",),
        reach=MAIN_RIVER,
        latitude=44.6680551,
        longitude=-86.0348123,
    ),
    _Station(
        "PLIA-DEAD",
        "North Branch at Deadstream",
        ("Dead", "NB Dead"),
        reach=NORTH_BRANCH,
        short_name="Deadstream",
    ),
    _Station("PLIA-COLLISON", "Collison Creek", ("Collison",), reach=TRIBUTARY),
    _Station(
        "PLIA-INDHILL", "North Branch at Ind Hill", ("Ind Hill", "NB Ind Hill"), reach=NORTH_BRANCH
    ),
    _Station(
        "PLIA-BILXER", "Bilxer Creek", ("Bilxer Creek", "NewSite4", "New Site 4"), reach=TRIBUTARY
    ),
    _Station("PLIA-NEWSITE5", "New Site 5", ("NewSite5", "New Site 5")),
    _Station("PLIA-NEWSITE6", "New Site 6", ("NewSite6", "New Site 6")),
)

_LABELS = {s.site: s.label for s in STATIONS}


def site_label(site: str) -> str:
    """The short name readers see for a station, from its key in the data."""
    return _LABELS.get(site, site)


#: Aliases that say something the station name does not, so a human had to decide the match.
#: The lab's "Lake Ann Rd" is M 665, not Reynolds, although Reynolds is the Lake Ann outlet: the
#: workbook files the lab's average for it, 12.89 on 2026-08-13, under M 665.
_ADJUDICATED = {
    "Lake Ann Rd": "PLIA workbook, Stream Chemistry!AD53",
    "NewSite4": "PLIA workbook, Import Data!O29 (audit DEF-02)",
    "New Site 4": "PLIA workbook, Import Data!O29 (audit DEF-02)",
}


def _get_or_create(
    session: Session, model: type[ModelT], key: dict[str, Any], **values: Any
) -> ModelT:
    row = session.scalars(select(model).filter_by(**key)).one_or_none()
    if row is None:
        row = model(**key, **values)
        session.add(row)
        session.flush()
    return row


def grant_role(
    session: Session, email: str, role_name: str, *, org_identifier: str = PLIA
) -> OrgMembership:
    """Give ``email`` an active role in an organization, creating the user if needed."""
    user = _get_or_create(session, AppUser, {"email": email.strip().lower()})
    role = session.scalars(select(Role).filter_by(role_name=role_name)).one()
    org = session.scalars(select(Organization).filter_by(org_identifier=org_identifier)).one()
    membership = _get_or_create(
        session,
        OrgMembership,
        {"app_user_id": user.id, "organization_id": org.id, "role_id": role.id},
    )
    membership.member_status = "active"
    session.flush()
    return membership


def seed_reference_data(session: Session, *, program_admin_email: str | None = None) -> None:
    """Create any missing reference rows. Flushes; the caller commits.

    Approving and publishing need a ``program_admin``. Pass ``program_admin_email`` to create the
    first one.
    """
    for name, description in ROLES.items():
        _get_or_create(session, Role, {"role_name": name}, description=description)

    units = {
        code: _get_or_create(session, Unit, {"unit_code": code}, description=description).id
        for code, description in UNITS.items()
    }
    characteristics = {
        (name, fraction): _get_or_create(
            session,
            Characteristic,
            {"characteristic_name": name, "sample_fraction": fraction},
            characteristic_group=group,
        ).id
        for (name, fraction), group in CHARACTERISTICS.items()
    }
    methods = {
        identifier: _get_or_create(
            session,
            Method,
            {"method_context": PLIA, "method_identifier": identifier},
            method_name=name,
            grandfathered=True,
        ).id
        for identifier, name in METHODS.items()
    }
    for term, mapping in CROSSWALK.items():
        targets: dict[str, uuid.UUID] = {
            "characteristic": characteristics[mapping.characteristic],
            "unit": units[mapping.unit],
            "method": methods[mapping.method],
        }
        for domain, canonical_id in targets.items():
            _get_or_create(
                session,
                VocabAlias,
                {"vocab_domain": domain, "source_system": PLIA, "source_term": term},
                canonical_id=canonical_id,
            )

    org = _get_or_create(
        session,
        Organization,
        # A placeholder: EPA assigns the real WQX organization ID when PLIA or NMWC registers.
        {"org_identifier": PLIA},
        org_name="Platte Lake Improvement Association",
        org_type="lake association",
    )
    _get_or_create(
        session,
        Project,
        {"organization_id": org.id, "project_identifier": PROJECT_IDENTIFIER},
        project_name="PLIA consent-judgment phosphorus program",
        description=(
            "Lake and tributary monitoring supporting the 2000 Consent Judgment limit of "
            "8.0 ug/L volume-weighted total phosphorus in Big Platte Lake."
        ),
    )
    waterbodies = {
        slug: _get_or_create(
            session,
            Waterbody,
            {"public_slug": slug},
            waterbody_name=name,
            waterbody_type=kind,
            county="Benzie",
            huc_code=_HUC8,
        ).id
        for slug, (name, kind) in WATERBODIES.items()
    }
    for station in STATIONS:
        location = _get_or_create(
            session,
            MonitoringLocation,
            {"organization_id": org.id, "location_identifier": station.identifier},
            waterbody_id=waterbodies[station.slug],
            location_name=station.name,
            location_type="Lake" if station.slug == LAKE_SLUG else "River/Stream",
            latitude=station.latitude,
            longitude=station.longitude,
        )
        for alias in station.aliases:
            adjudicated_by = _ADJUDICATED.get(alias)
            _get_or_create(
                session,
                LocationAlias,
                {"source_system": PLIA, "alias_text": alias},
                monitoring_location_id=location.id,
                match_status="confirmed" if adjudicated_by else "auto_matched",
                adjudicated_by=adjudicated_by,
            )
    _get_or_create(
        session,
        Threshold,
        {
            "characteristic_id": characteristics[_TP],
            "waterbody_id": waterbodies[LAKE_SLUG],
            "unit_id": units["ug/L"],
            "basis": _CONSENT_JUDGMENT_BASIS,
        },
        max_value=CONSENT_JUDGMENT_LIMIT_UG_L,
        status_label="good",
    )
    if program_admin_email:
        grant_role(session, program_admin_email, PROGRAM_ADMIN)
