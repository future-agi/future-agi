"""Audited connector hosts that do not resolve in DNS (NXDOMAIN / NODATA)
or point at non-production demo/sandbox/placeholder origins.

Mirrors frontend/src/sections/gateway/connectors/unreachable-hosts.js so the
backend catalog planner and tool router refuse dead/placeholder endpoints
consistently across API, UI, SDK, and Virtual MCP consumers.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

ENDPOINT_UNREACHABLE_REASON = "endpoint_unreachable"

_URL_HOST_RE = re.compile(r"^https?://([^/?#]+)", re.IGNORECASE)

# BEGIN GENERATED UNREACHABLE_CONNECTOR_HOSTS
UNREACHABLE_CONNECTOR_HOSTS: frozenset[str] = frozenset(
    {
        "admin.cloud-ara.tyk.io",
        "api.acryldata.io",
        "api.acumatica.com",
        "api.ada.cx",
        "api.agiloft.com",
        "api.alation.com",
        "api.anaqua.com",
        "api.anomalo.com",
        "api.appdynamics.com",
        "api.asknicely.com",
        "api.auditboard.com",
        "api.bardeen.ai",
        "api.benchling.com",
        "api.beyondtrustcloud.com",
        "api.blackline.com",
        "api.bluenotary.us",
        "api.blueprismcloud.com",
        "api.cakeequity.com",
        "api.camunda.io",
        "api.canopyservicing.com",
        "api.canvasmedical.com",
        "api.celerdata.com",
        "api.checkmk.com",
        "api.chronosphere.io",
        "api.clarifai.com",
        "api.cloud.risingwave.com",
        "api.collibra.com",
        "api.coupahost.com",
        "api.cyberark.com",
        "api.data-1.use1.tembo.io",
        "api.dataiku.com",
        "api.decodable.co",
        "api.delighted.com",
        "api.diligent.com",
        "api.docebo.com",
        "api.dotmatics.com",
        "api.ehs.com",
        "api.emotive.io",
        "api.epicor.com",
        "api.eqvista.com",
        "api.flipt.io",
        "api.fusionauth.io",
        "api.gainsightcloud.com",
        "api.getbenepass.com",
        "api.gladly.com",
        "api.glassbox.com",
        "api.glean.com",
        "api.gooddata.com",
        "api.gr4vy.app",
        "api.grasshopper.com",
        "api.grouparoo.com",
        "api.highlight.io",
        "api.humanloop.com",
        "api.hunters.security",
        "api.icertis.com",
        "api.ifs.cloud",
        "api.immuta.com",
        "api.instana.io",
        "api.integrately.com",
        "api.intelex.com",
        "api.jedox.com",
        "api.jirav.com",
        "api.jitterbit.com",
        "api.june.so",
        "api.kastle.com",
        "api.khoros.com",
        "api.kubecost.com",
        "api.kyriba.com",
        "api.lakefs.cloud",
        "api.later.com",
        "api.ledgy.com",
        "api.lepton.ai",
        "api.liveagent.com",
        "api.localyze.com",
        "api.logicgate.com",
        "api.loom.com",
        "api.lottiefiles.com",
        "api.magento.com",
        "api.malbek.io",
        "api.manh.com",
        "api.marketintelligence.spglobal.com",
        "api.marketo.com",
        "api.matillion.com",
        "api.mirakl.net",
        "api.nooks.ai",
        "api.nuix.com",
        "api.open-metadata.org",
        "api.origamirisk.com",
        "api.orum.com",
        "api.pandium.com",
        "api.persuit.com",
        "api.planful.com",
        "api.play.ht",
        "api.prophecy.io",
        "api.qlikcloud.com",
        "api.rancher.io",
        "api.relay.app",
        "api.relevanceai.com",
        "api.remotion.dev",
        "api.rows.com",
        "api.runpanther.io",
        "api.runway.com",
        "api.salt.security",
        "api.saltoks.com",
        "api.selectstar.com",
        "api.shareworks.com",
        "api.showpad.com",
        "api.signoz.io",
        "api.sirion.ai",
        "api.sketch.com",
        "api.sonatype.com",
        "api.spacelift.io",
        "api.sprinto.com",
        "api.stampli.com",
        "api.starburst.io",
        "api.strapi.io",
        "api.striim.com",
        "api.surescripts.com",
        "api.swiftlane.com",
        "api.swymrelay.com",
        "api.teamcity.jetbrains.com",
        "api.tecton.ai",
        "api.tesorio.com",
        "api.tigrisdata.cloud",
        "api.tines.com",
        "api.tractionguest.com",
        "api.ujet.co",
        "api.vanillaforums.com",
        "api.vault.thoughtmachine.net",
        "api.vespa-cloud.com",
        "api.volusion.com",
        "api.xdr.us.paloaltonetworks.com",
        "api.yardi.com",
        "api.zabbix.com",
        "app.hatchet.run",
        "app.redash.io",
        "b1.sap.com",
        "cc-api.adobe.io",
        "cloud.dgraph.io",
        "cloud.questdb.io",
        "console.min.io",
        "coreapps.congacloud.com",
        "developer-api.bringg.com",
        "erp.operations.dynamics.com",
        "fa.oraclecloud.com",
        "gate.spinnaker.io",
        "live.dynatrace.com",
        "mcp.15five.com",
        "mcp.abtasty.com",
        "mcp.acast.com",
        "mcp.accurate.com",
        "mcp.airbnb.com",
        "mcp.airvisual.com",
        "mcp.aiven.io",
        "mcp.akeyless.io",
        "mcp.aleph-alpha.com",
        "mcp.alignedup.com",
        "mcp.allbound.com",
        "mcp.alphafold.ebi.ac.uk",
        "mcp.altana.ai",
        "mcp.analyticsapi.zoho.com",
        "mcp.anaqua.com",
        "mcp.ankorstore.com",
        "mcp.apexfintechsolutions.com",
        "mcp.api.eia.gov",
        "mcp.api.usaspending.gov",
        "mcp.api.weather.gov",
        "mcp.app.hopsworks.ai",
        "mcp.appian.com",
        "mcp.arxiv.org",
        "mcp.astra.datastax.com",
        "mcp.au10tix.com",
        "mcp.avidxchange.com",
        "mcp.azure.com",
        "mcp.balto.ai",
        "mcp.basistheory.com",
        "mcp.basware.com",
        "mcp.beacons.ai",
        "mcp.beautiful.ai",
        "mcp.behance.net",
        "mcp.betterup.com",
        "mcp.biorender.com",
        "mcp.biorxiv.org",
        "mcp.bizagi.com",
        "mcp.bizzabo.com",
        "mcp.bugcrowd.com",
        "mcp.buymeacoffee.com",
        "mcp.capacities.io",
        "mcp.captivateiq.com",
        "mcp.cargoai.co",
        "mcp.caspio.com",
        "mcp.castellum.ai",
        "mcp.catalog.data.gov",
        "mcp.catalyst.io",
        "mcp.causal.app",
        "mcp.cds.climate.copernicus.eu",
        "mcp.censys.io",
        "mcp.chainguard.dev",
        "mcp.checkhq.com",
        "mcp.checklyhq.com",
        "mcp.chronosphere.io",
        "mcp.churnzero.com",
        "mcp.clarivate.com",
        "mcp.cleanlab.ai",
        "mcp.clearscope.io",
        "mcp.clickfunnels.com",
        "mcp.clientsuccess.com",
        "mcp.clover.com",
        "mcp.cma-cgm.com",
        "mcp.cobalt.io",
        "mcp.cockroachlabs.cloud",
        "mcp.codacy.com",
        "mcp.codecov.io",
        "mcp.cognos.ibm.com",
        "mcp.conductor.com",
        "mcp.conductorone.com",
        "mcp.conekta.com",
        "mcp.confident-ai.com",
        "mcp.consensus.app",
        "mcp.corelogic.com",
        "mcp.coschedule.com",
        "mcp.costar.com",
        "mcp.couchbase.com",
        "mcp.count.co",
        "mcp.crazyegg.com",
        "mcp.cresta.com",
        "mcp.cronitor.io",
        "mcp.csdisco.com",
        "mcp.csod.com",
        "mcp.cybersource.com",
        "mcp.cycode.com",
        "mcp.darktrace.com",
        "mcp.dash0.com",
        "mcp.dashlane.com",
        "mcp.dat.com",
        "mcp.data.imf.org",
        "mcp.data.nasdaq.com",
        "mcp.datarobot.com",
        "mcp.decagon.ai",
        "mcp.didww.com",
        "mcp.docketalarm.com",
        "mcp.dolby.io",
        "mcp.domino.ai",
        "mcp.dooly.ai",
        "mcp.drivewealth.com",
        "mcp.dualentry.com",
        "mcp.dust.tt",
        "mcp.dynatrace.com",
        "mcp.earthdata.nasa.gov",
        "mcp.earthquake.usgs.gov",
        "mcp.ebi.ac.uk",
        "mcp.ec.europa.eu",
        "mcp.ecovadis.com",
        "mcp.egnyte.com",
        "mcp.eightfold.ai",
        "mcp.elasticpath.com",
        "mcp.electroneek.com",
        "mcp.elicit.com",
        "mcp.elliptic.co",
        "mcp.emburse.com",
        "mcp.encord.com",
        "mcp.enphaseenergy.com",
        "mcp.eodhd.com",
        "mcp.epidemicsound.com",
        "mcp.eqs.com",
        "mcp.equals.com",
        "mcp.equifax.com",
        "mcp.europepmc.org",
        "mcp.everstage.com",
        "mcp.everstream.ai",
        "mcp.expeditors.com",
        "mcp.fabric.inc",
        "mcp.fadv.com",
        "mcp.fastly.com",
        "mcp.feast.dev",
        "mcp.finicity.com",
        "mcp.fiscal.ai",
        "mcp.fitchsolutions.com",
        "mcp.flowable.com",
        "mcp.flowroute.com",
        "mcp.fly.io",
        "mcp.forwardemail.net",
        "mcp.fr24api.flightradar24.com",
        "mcp.fragomen.com",
        "mcp.frends.com",
        "mcp.funnel.io",
        "mcp.getfeedback.com",
        "mcp.getmaxim.ai",
        "mcp.getport.io",
        "mcp.getshogun.com",
        "mcp.getunleash.io",
        "mcp.getyourguide.com",
        "mcp.goteleport.com",
        "mcp.h2o.ai",
        "mcp.hackerone.com",
        "mcp.hapag-lloyd.com",
        "mcp.harvey.ai",
        "mcp.hcm.oraclecloud.com",
        "mcp.hebbia.ai",
        "mcp.hirevue.com",
        "mcp.hive.com",
        "mcp.hotelbeds.com",
        "mcp.hoxhunt.com",
        "mcp.hpo.jax.org",
        "mcp.hub.knime.com",
        "mcp.hyperwallet.com",
        "mcp.impartner.com",
        "mcp.importyeti.com",
        "mcp.inflection.ai",
        "mcp.informatica.com",
        "mcp.inngest.com",
        "mcp.insperity.com",
        "mcp.invoca.com",
        "mcp.ion.cesium.com",
        "mcp.ivalua.com",
        "mcp.iyzico.com",
        "mcp.jaggaer.com",
        "mcp.jumio.com",
        "mcp.junip.co",
        "mcp.kameleoon.com",
        "mcp.kantata.com",
        "mcp.kapwing.com",
        "mcp.kashflow.com",
        "mcp.keepersecurity.com",
        "mcp.kegg.jp",
        "mcp.klaxoon.com",
        "mcp.klevu.com",
        "mcp.ko-fi.com",
        "mcp.kodif.io",
        "mcp.konghq.com",
        "mcp.koyfin.com",
        "mcp.krispcall.com",
        "mcp.kuehne-nagel.com",
        "mcp.langdb.ai",
        "mcp.ledgy.com",
        "mcp.legaltracker.com",
        "mcp.lexisnexis.com",
        "mcp.litify.com",
        "mcp.loinc.org",
        "mcp.loomly.com",
        "mcp.loops.so",
        "mcp.loox.io",
        "mcp.loris.ai",
        "mcp.lseg.com",
        "mcp.ltl-api.xpo.com",
        "mcp.magicbell.com",
        "mcp.magnolia-cms.com",
        "mcp.mail.zoho.com",
        "mcp.mangopay.com",
        "mcp.marketmuse.com",
        "mcp.measured.com",
        "mcp.medius.com",
        "mcp.megaphone.fm",
        "mcp.meliopayments.com",
        "mcp.mem.ai",
        "mcp.mendix.com",
        "mcp.microstrategy.com",
        "mcp.mineraltree.com",
        "mcp.moodysanalytics.com",
        "mcp.msc.com",
        "mcp.mural.co",
        "mcp.neo4j.io",
        "mcp.netatmo.com",
        "mcp.niftypm.com",
        "mcp.nintex.com",
        "mcp.nosto.com",
        "mcp.novita.ai",
        "mcp.npiregistry.cms.hhs.gov",
        "mcp.nuvei.com",
        "mcp.nx.app",
        "mcp.observe.ai",
        "mcp.octopus.com",
        "mcp.onfido.com",
        "mcp.ooma.com",
        "mcp.opal.dev",
        "mcp.open-meteo.com",
        "mcp.openrouteservice.org",
        "mcp.opensky-network.org",
        "mcp.openstreetmap.org",
        "mcp.opn.ooo",
        "mcp.opslevel.com",
        "mcp.orbit.bostondynamics.com",
        "mcp.order.co",
        "mcp.outsystems.com",
        "mcp.ox.security",
        "mcp.panjiva.com",
        "mcp.paradime.io",
        "mcp.parasail.io",
        "mcp.patreon.com",
        "mcp.paycom.com",
        "mcp.paymoapp.com",
        "mcp.paymongo.com",
        "mcp.payplug.com",
        "mcp.pega.com",
        "mcp.penpot.app",
        "mcp.pexels.com",
        "mcp.phenom.com",
        "mcp.phind.com",
        "mcp.placetel.de",
        "mcp.planetscale.com",
        "mcp.planhat.com",
        "mcp.podia.com",
        "mcp.prelude.so",
        "mcp.profitwell.com",
        "mcp.pulumi.com",
        "mcp.purpleair.com",
        "mcp.quickbase.com",
        "mcp.rcsb.org",
        "mcp.redfin.com",
        "mcp.reflect.app",
        "mcp.reka.ai",
        "mcp.reveal.co",
        "mcp.rillet.com",
        "mcp.ringover.com",
        "mcp.roamresearch.com",
        "mcp.rome2rio.com",
        "mcp.routable.com",
        "mcp.run.adp.com",
        "mcp.rxnav.nlm.nih.gov",
        "mcp.saia.com",
        "mcp.samcart.com",
        "mcp.sapanalytics.cloud",
        "mcp.sardine.ai",
        "mcp.satismeter.com",
        "mcp.saviyntcloud.com",
        "mcp.scoro.com",
        "mcp.sdmx.oecd.org",
        "mcp.securityscorecard.io",
        "mcp.sellfy.com",
        "mcp.semanticscholar.org",
        "mcp.sendtrumpet.com",
        "mcp.shareworks.com",
        "mcp.shuftipro.com",
        "mcp.sierra.ai",
        "mcp.signifyd.com",
        "mcp.simplelegal.com",
        "mcp.sipgate.io",
        "mcp.smokeball.com",
        "mcp.snomedtools.org",
        "mcp.solaredge.com",
        "mcp.sonar.freightwaves.com",
        "mcp.sonarcloud.io",
        "mcp.sovos.com",
        "mcp.spacelift.io",
        "mcp.spellbook.legal",
        "mcp.spiff.com",
        "mcp.spreaker.com",
        "mcp.stadiamaps.com",
        "mcp.statsig.com",
        "mcp.staxpayments.com",
        "mcp.steep.app",
        "mcp.strongdm.com",
        "mcp.studio.nebius.ai",
        "mcp.subscript.com",
        "mcp.suno.com",
        "mcp.superannotate.com",
        "mcp.supermetrics.com",
        "mcp.switch-bot.com",
        "mcp.synctera.com",
        "mcp.tailscale.com",
        "mcp.talend.com",
        "mcp.tana.inc",
        "mcp.telesign.com",
        "mcp.testrail.io",
        "mcp.tiingo.com",
        "mcp.tobikodata.com",
        "mcp.tremendous.com",
        "mcp.trinet.com",
        "mcp.tripo3d.ai",
        "mcp.trolley.com",
        "mcp.turso.tech",
        "mcp.tymeshift.com",
        "mcp.typesense.org",
        "mcp.udio.com",
        "mcp.ultimate.ai",
        "mcp.uniform.dev",
        "mcp.unify.ai",
        "mcp.uniprot.org",
        "mcp.unqork.com",
        "mcp.uptodate.com",
        "mcp.useplunk.com",
        "mcp.userlist.com",
        "mcp.v7labs.com",
        "mcp.vellum.ai",
        "mcp.veza.com",
        "mcp.viator.com",
        "mcp.vitally.io",
        "mcp.vlex.com",
        "mcp.walkscore.com",
        "mcp.webmethods.io",
        "mcp.westlaw.com",
        "mcp.windsor.ai",
        "mcp.wisepops.com",
        "mcp.withmartian.com",
        "mcp.wolframalpha.com",
        "mcp.wootric.com",
        "mcp.workfront.adobe.com",
        "mcp.workfusion.com",
        "mcp.workiva.com",
        "mcp.xata.io",
        "mcp.yodlee.com",
        "mcp.yokoy.io",
        "mcp.zonos.com",
        "my.s4hana.cloud.sap",
        "oneroster-api.classlink.com",
        "open.shopline.com",
        "openam.forgerock.com",
        "portal-api.platform.quix.io",
        "portal.bynder.com",
        "search.patentsview.org",
        "suitetalk.api.netsuite.com",
        "vault.veevavault.com",
    }
)
# END GENERATED UNREACHABLE_CONNECTOR_HOSTS


def extract_static_host(url_template: str | None) -> str | None:
    """Extract a static lowercase hostname from a URL template.

    Returns None for templated hostnames such as https://{account}.vendor.com
    whose real host is supplied by the customer at connect time.
    """
    if not isinstance(url_template, str):
        return None
    match = _URL_HOST_RE.match(url_template.strip())
    if not match:
        return None
    authority = match.group(1)
    if "{" in authority or "}" in authority:
        return None
    host = authority.split(":", 1)[0].strip().lower().rstrip(".")
    return host or None


def is_demo_or_placeholder_host(
    host: str | None, *, include_example_domain: bool = False
) -> bool:
    """Return True for public demo, sandbox, or placeholder tenant hosts."""
    h = (host or "").strip().lower().rstrip(".")
    if not h or h == "localhost" or h.endswith((".test", ".invalid", ".localhost")):
        return False
    if h == "moodledemo.net" or h.endswith(".moodledemo.net"):
        return True
    labels = h.split(".")
    for label in labels:
        if label in ("demo", "sandbox") or label.startswith(
            ("demo-", "sandbox-", "your-")
        ):
            return True
        if include_example_domain and label == "example":
            return True
    return False


def is_unreachable_host(host: str | None) -> bool:
    """Return True when host is in the audited NXDOMAIN / NODATA set."""
    if not isinstance(host, str):
        return False
    h = host.strip().lower().rstrip(".")
    return bool(h and h in UNREACHABLE_CONNECTOR_HOSTS)


def provider_has_host_selector(provider: Mapping) -> bool:
    """Return True when the provider declares a customer-supplied host selector."""
    auth = provider.get("auth")
    if not isinstance(auth, Mapping):
        return False
    parts = []
    for key in ("credentialParts", "parts"):
        raw = auth.get(key)
        if isinstance(raw, list):
            parts.extend(raw)
    return any(
        isinstance(pt, Mapping) and pt.get("kind") in ("host", "host_selector")
        for pt in parts
    )


def provider_is_explicit_sandbox(provider: Mapping) -> bool:
    """Return True for explicitly named OAuth sandbox providers (e.g. Salesforce sandbox)."""
    pid = str(provider.get("id") or "").lower()
    auth = provider.get("auth")
    auth_kind = auth.get("kind") if isinstance(auth, Mapping) else None
    return "sandbox" in pid and auth_kind in ("oauth2", "mcp_oauth")


def rest_provider_demo_or_placeholder_host(provider: Mapping) -> str | None:
    """Return the first demo/placeholder REST x-origin host if no host selector exists."""
    if provider_has_host_selector(provider):
        return None
    tools = provider.get("tools")
    items = tools.get("items") if isinstance(tools, Mapping) else None
    if not isinstance(items, list):
        return None
    for tool in items:
        if not isinstance(tool, Mapping):
            continue
        schema = tool.get("inputSchema")
        origin = schema.get("x-origin") if isinstance(schema, Mapping) else None
        host = extract_static_host(origin)
        if host and is_demo_or_placeholder_host(host, include_example_domain=True):
            return host
    return None


def rest_provider_unreachable_origin_host(provider: Mapping) -> str | None:
    """Return the first audited NXDOMAIN/NODATA REST x-origin host if no host selector exists."""
    if provider_has_host_selector(provider):
        return None
    tools = provider.get("tools")
    items = tools.get("items") if isinstance(tools, Mapping) else None
    if not isinstance(items, list):
        return None
    for tool in items:
        if not isinstance(tool, Mapping):
            continue
        schema = tool.get("inputSchema")
        origin = schema.get("x-origin") if isinstance(schema, Mapping) else None
        host = extract_static_host(origin)
        if host and is_unreachable_host(host):
            return host
    return None


def transport_url_bad_host(provider: Mapping) -> tuple[str, str] | None:
    """Check provider transport.url for unreachable or placeholder/demo hosts.

    Returns (reason, host) where reason is "unreachable" or "placeholder_or_demo",
    or None when the transport host is acceptable.
    """
    transport = provider.get("transport")
    url = transport.get("url") if isinstance(transport, Mapping) else None
    host = extract_static_host(url)
    if not host:
        return None
    if is_unreachable_host(host):
        if provider_is_explicit_sandbox(provider) and host == "test.salesforce.com":
            return None
        return ("unreachable", host)
    if is_demo_or_placeholder_host(host) and not provider_is_explicit_sandbox(provider):
        return ("placeholder_or_demo", host)
    return None
