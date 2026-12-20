// Audited connector hosts verified unreachable (NXDOMAIN / NODATA / HTTP 404)
// derived from agentcc-gateway/catalog/connectors/dead-hosts.json.
// Providers pointing at these hosts are never presented as available or
// verified in the connector marketplace.

export const UNREACHABLE_HOST_REASON = "endpoint_unreachable";

// BEGIN GENERATED UNREACHABLE_CONNECTOR_HOSTS
export const UNREACHABLE_CONNECTOR_HOSTS = new Set([
  "admin.cloud-ara.tyk.io",
  "api.acryldata.io", // gitleaks:allow
  "api.acumatica.com", // gitleaks:allow
  "api.ada.cx", // gitleaks:allow
  "api.agiloft.com", // gitleaks:allow
  "api.alation.com", // gitleaks:allow
  "api.anaqua.com", // gitleaks:allow
  "api.anomalo.com", // gitleaks:allow
  "api.appdynamics.com", // gitleaks:allow
  "api.asknicely.com", // gitleaks:allow
  "api.auditboard.com", // gitleaks:allow
  "api.bardeen.ai", // gitleaks:allow
  "api.benchling.com", // gitleaks:allow
  "api.beyondtrustcloud.com", // gitleaks:allow
  "api.blackline.com", // gitleaks:allow
  "api.bluenotary.us", // gitleaks:allow
  "api.blueprismcloud.com", // gitleaks:allow
  "api.cakeequity.com", // gitleaks:allow
  "api.camunda.io", // gitleaks:allow
  "api.canopyservicing.com", // gitleaks:allow
  "api.canvasmedical.com", // gitleaks:allow
  "api.celerdata.com", // gitleaks:allow
  "api.checkmk.com", // gitleaks:allow
  "api.chronosphere.io", // gitleaks:allow
  "api.clarifai.com", // gitleaks:allow
  "api.cloud.risingwave.com", // gitleaks:allow
  "api.collibra.com", // gitleaks:allow
  "api.coupahost.com", // gitleaks:allow
  "api.cyberark.com", // gitleaks:allow
  "api.data-1.use1.tembo.io", // gitleaks:allow
  "api.dataiku.com", // gitleaks:allow
  "api.decodable.co", // gitleaks:allow
  "api.delighted.com", // gitleaks:allow
  "api.diligent.com", // gitleaks:allow
  "api.docebo.com", // gitleaks:allow
  "api.dotmatics.com", // gitleaks:allow
  "api.ehs.com", // gitleaks:allow
  "api.emotive.io", // gitleaks:allow
  "api.epicor.com", // gitleaks:allow
  "api.eqvista.com", // gitleaks:allow
  "api.flipt.io", // gitleaks:allow
  "api.fusionauth.io", // gitleaks:allow
  "api.gainsightcloud.com", // gitleaks:allow
  "api.getbenepass.com", // gitleaks:allow
  "api.gladly.com", // gitleaks:allow
  "api.glassbox.com", // gitleaks:allow
  "api.glean.com", // gitleaks:allow
  "api.gooddata.com", // gitleaks:allow
  "api.gr4vy.app", // gitleaks:allow
  "api.grasshopper.com", // gitleaks:allow
  "api.grouparoo.com", // gitleaks:allow
  "api.highlight.io", // gitleaks:allow
  "api.humanloop.com", // gitleaks:allow
  "api.hunters.security", // gitleaks:allow
  "api.icertis.com", // gitleaks:allow
  "api.ifs.cloud", // gitleaks:allow
  "api.immuta.com", // gitleaks:allow
  "api.instana.io", // gitleaks:allow
  "api.integrately.com", // gitleaks:allow
  "api.intelex.com", // gitleaks:allow
  "api.jedox.com", // gitleaks:allow
  "api.jirav.com", // gitleaks:allow
  "api.jitterbit.com", // gitleaks:allow
  "api.june.so", // gitleaks:allow
  "api.kastle.com", // gitleaks:allow
  "api.khoros.com", // gitleaks:allow
  "api.kubecost.com", // gitleaks:allow
  "api.kyriba.com", // gitleaks:allow
  "api.lakefs.cloud", // gitleaks:allow
  "api.later.com", // gitleaks:allow
  "api.ledgy.com", // gitleaks:allow
  "api.lepton.ai", // gitleaks:allow
  "api.liveagent.com", // gitleaks:allow
  "api.localyze.com", // gitleaks:allow
  "api.logicgate.com", // gitleaks:allow
  "api.loom.com", // gitleaks:allow
  "api.lottiefiles.com", // gitleaks:allow
  "api.magento.com", // gitleaks:allow
  "api.malbek.io", // gitleaks:allow
  "api.manh.com", // gitleaks:allow
  "api.marketintelligence.spglobal.com", // gitleaks:allow
  "api.marketo.com", // gitleaks:allow
  "api.matillion.com", // gitleaks:allow
  "api.mirakl.net", // gitleaks:allow
  "api.nooks.ai", // gitleaks:allow
  "api.nuix.com", // gitleaks:allow
  "api.open-metadata.org", // gitleaks:allow
  "api.origamirisk.com", // gitleaks:allow
  "api.orum.com", // gitleaks:allow
  "api.pandium.com", // gitleaks:allow
  "api.persuit.com", // gitleaks:allow
  "api.planful.com", // gitleaks:allow
  "api.play.ht", // gitleaks:allow
  "api.prophecy.io", // gitleaks:allow
  "api.qlikcloud.com", // gitleaks:allow
  "api.rancher.io", // gitleaks:allow
  "api.relay.app", // gitleaks:allow
  "api.relevanceai.com", // gitleaks:allow
  "api.remotion.dev", // gitleaks:allow
  "api.rows.com", // gitleaks:allow
  "api.runpanther.io", // gitleaks:allow
  "api.runway.com", // gitleaks:allow
  "api.salt.security", // gitleaks:allow
  "api.saltoks.com", // gitleaks:allow
  "api.selectstar.com", // gitleaks:allow
  "api.shareworks.com", // gitleaks:allow
  "api.showpad.com", // gitleaks:allow
  "api.signoz.io", // gitleaks:allow
  "api.sirion.ai", // gitleaks:allow
  "api.sketch.com", // gitleaks:allow
  "api.sonatype.com", // gitleaks:allow
  "api.spacelift.io", // gitleaks:allow
  "api.sprinto.com", // gitleaks:allow
  "api.stampli.com", // gitleaks:allow
  "api.starburst.io", // gitleaks:allow
  "api.strapi.io", // gitleaks:allow
  "api.striim.com", // gitleaks:allow
  "api.surescripts.com", // gitleaks:allow
  "api.swiftlane.com", // gitleaks:allow
  "api.swymrelay.com", // gitleaks:allow
  "api.teamcity.jetbrains.com", // gitleaks:allow
  "api.tecton.ai", // gitleaks:allow
  "api.tesorio.com", // gitleaks:allow
  "api.tigrisdata.cloud", // gitleaks:allow
  "api.tines.com", // gitleaks:allow
  "api.tractionguest.com", // gitleaks:allow
  "api.ujet.co", // gitleaks:allow
  "api.vanillaforums.com", // gitleaks:allow
  "api.vault.thoughtmachine.net", // gitleaks:allow
  "api.vespa-cloud.com", // gitleaks:allow
  "api.volusion.com", // gitleaks:allow
  "api.xdr.us.paloaltonetworks.com", // gitleaks:allow
  "api.yardi.com", // gitleaks:allow
  "api.zabbix.com", // gitleaks:allow
  "app.hatchet.run",
  "app.redash.io",
  "b1.sap.com",
  "cc-api.adobe.io", // gitleaks:allow
  "cloud.dgraph.io",
  "cloud.questdb.io",
  "console.min.io",
  "coreapps.congacloud.com",
  "developer-api.bringg.com", // gitleaks:allow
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
  "mcp.analyticsapi.zoho.com", // gitleaks:allow
  "mcp.anaqua.com",
  "mcp.ankorstore.com",
  "mcp.apexfintechsolutions.com",
  "mcp.api.eia.gov", // gitleaks:allow
  "mcp.api.usaspending.gov", // gitleaks:allow
  "mcp.api.weather.gov", // gitleaks:allow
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
  "mcp.fr24api.flightradar24.com", // gitleaks:allow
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
  "mcp.ltl-api.xpo.com", // gitleaks:allow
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
  "oneroster-api.classlink.com", // gitleaks:allow
  "open.shopline.com",
  "openam.forgerock.com",
  "portal-api.platform.quix.io", // gitleaks:allow
  "portal.bynder.com",
  "search.patentsview.org",
  "suitetalk.api.netsuite.com", // gitleaks:allow
  "vault.veevavault.com",
]);
// END GENERATED UNREACHABLE_CONNECTOR_HOSTS

export function extractProviderHost(urlTemplate) {
  if (typeof urlTemplate !== "string") return null;
  const trimmed = urlTemplate.trim();
  const match = /^https?:\/\/([^/?#]+)/i.exec(trimmed);
  if (!match) return null;
  const authority = match[1];
  // Keep templated subdomain/host providers connectable: their real host is
  // supplied by the user via url_variables (e.g. {account}.vendor.com).
  if (authority.includes("{") || authority.includes("}")) return null;
  return authority.split(":")[0].toLowerCase().replace(/\.$/, "") || null;
}

export function isPlaceholderOrDemoHost(
  host,
  { includeExampleDomain = false } = {},
) {
  const h =
    typeof host === "string"
      ? host.trim().toLowerCase().replace(/\.$/, "")
      : "";
  if (!h || h === "localhost" || /\.(test|invalid|localhost)$/.test(h)) {
    return false;
  }
  if (h === "moodledemo.net" || h.endsWith(".moodledemo.net")) {
    return true;
  }
  return h.split(".").some(
    (label) =>
      label === "demo" ||
      label === "sandbox" ||
      (includeExampleDomain && label === "example") ||
      label.startsWith("demo-") ||
      label.startsWith("sandbox-") ||
      label.startsWith("your-"),
  );
}

export function providerHasHostSelector(provider) {
  if (!provider || typeof provider !== "object") return false;
  const parts = [
    ...(Array.isArray(provider.credential?.customer_parts)
      ? provider.credential.customer_parts
      : []),
    ...(Array.isArray(provider.auth?.credentialParts)
      ? provider.auth.credentialParts
      : []),
    ...(Array.isArray(provider.auth?.parts) ? provider.auth.parts : []),
  ];
  return parts.some(
    (part) =>
      part &&
      typeof part === "object" &&
      (part.kind === "host_selector" || part.kind === "host"),
  );
}

function isExplicitOAuthSandboxProvider(provider) {
  const id = String(provider?.id || "").toLowerCase();
  const kind = provider?.credential?.kind || provider?.auth?.kind;
  return (
    id.includes("sandbox") &&
    (kind === "oauth" || kind === "oauth2" || kind === "mcp_oauth")
  );
}

export function isUnreachableOrPlaceholderUrl(
  urlTemplate,
  { allowSandbox = false, hasHostSelector = false } = {},
) {
  const host = extractProviderHost(urlTemplate);
  if (!host) return false;
  if (UNREACHABLE_CONNECTOR_HOSTS.has(host)) {
    if (allowSandbox && host === "test.salesforce.com") return false;
    return true;
  }
  if (!hasHostSelector && !allowSandbox && isPlaceholderOrDemoHost(host)) {
    return true;
  }
  return false;
}

export function hasUnreachableHost(provider) {
  if (!provider || typeof provider !== "object") return false;
  const allowSandbox = isExplicitOAuthSandboxProvider(provider);
  const hasHostSelector = providerHasHostSelector(provider);
  if (
    isUnreachableOrPlaceholderUrl(provider.url_template, {
      allowSandbox,
      hasHostSelector,
    })
  ) {
    return true;
  }
  if (
    !hasHostSelector &&
    (isUnreachableOrPlaceholderUrl(provider.base_url, { allowSandbox }) ||
      isUnreachableOrPlaceholderUrl(provider.baseUrl, { allowSandbox }))
  ) {
    return true;
  }
  if (!hasHostSelector && Array.isArray(provider.tools)) {
    for (const tool of provider.tools) {
      const origin = tool?.inputSchema?.["x-origin"] || tool?.x_origin;
      if (isUnreachableOrPlaceholderUrl(origin, { allowSandbox })) {
        return true;
      }
    }
  }
  return false;
}
