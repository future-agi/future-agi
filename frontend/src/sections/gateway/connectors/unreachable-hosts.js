// Audited connector hosts verified unreachable (NXDOMAIN / NODATA) or
// demo/placeholder origins during the qa-1210 DNS census.
// Providers pointing at these hosts are never presented as available or
// verified in the connector marketplace.

export const UNREACHABLE_HOST_REASON = "endpoint_unreachable";

// BEGIN GENERATED UNREACHABLE_CONNECTOR_HOSTS
export const UNREACHABLE_CONNECTOR_HOSTS = new Set([
  "a.blazemeter.com",
  "a.eztexting.com",
  "accounting-documents.api.datev.de", // gitleaks:allow
  "acuityscheduling.com",
  "admin.cloud-ara.tyk.io",
  "admin.googleapis.com", // gitleaks:allow
  "ads-api.reddit.com", // gitleaks:allow
  "adsapi.snapchat.com", // gitleaks:allow
  "advertising-api.amazon.com", // gitleaks:allow
  "aeroapi.flightaware.com", // gitleaks:allow
  "alloydb.googleapis.com", // gitleaks:allow
  "analytics.adobe.io",
  "anypoint.mulesoft.com",
  "api-01.moengage.com", // gitleaks:allow
  "api-app2.simpletexting.com", // gitleaks:allow
  "api-atlas.nomic.ai", // gitleaks:allow
  "api-ch-gva-2.exoscale.com", // gitleaks:allow
  "api-dev.headspin.io", // gitleaks:allow
  "api-na1.niceincontact.com", // gitleaks:allow
  "api-p.tipalti.com", // gitleaks:allow
  "api-saas.mend.io", // gitleaks:allow
  "api-testbed.scrive.com", // gitleaks:allow
  "api-us2.pusher.com", // gitleaks:allow
  "api-v2.intrinio.com", // gitleaks:allow
  "api.100ms.live", // gitleaks:allow
  "api.abacum.io", // gitleaks:allow
  "api.abnormalplatform.com", // gitleaks:allow
  "api.acceldata.io", // gitleaks:allow
  "api.accounting.sage.com", // gitleaks:allow
  "api.acryldata.io", // gitleaks:allow
  "api.acumatica.com", // gitleaks:allow
  "api.ada.cx", // gitleaks:allow
  "api.addepar.com", // gitleaks:allow
  "api.adp.com", // gitleaks:allow
  "api.affirm.com", // gitleaks:allow
  "api.africastalking.com", // gitleaks:allow
  "api.aftership.com", // gitleaks:allow
  "api.agilecrm.com", // gitleaks:allow
  "api.agiloft.com", // gitleaks:allow
  "api.agora.io", // gitleaks:allow
  "api.agorapulse.com", // gitleaks:allow
  "api.ahasend.com", // gitleaks:allow
  "api.ai21.com", // gitleaks:allow
  "api.air.inc", // gitleaks:allow
  "api.airbase.io", // gitleaks:allow
  "api.airbrake.io", // gitleaks:allow
  "api.airbyte.com", // gitleaks:allow
  "api.aircall.io", // gitleaks:allow
  "api.airdata.com", // gitleaks:allow
  "api.airwallex.com", // gitleaks:allow
  "api.aiven.io", // gitleaks:allow
  "api.akamai.com", // gitleaks:allow
  "api.akutehealth.com", // gitleaks:allow
  "api.alation.com", // gitleaks:allow
  "api.albato.com", // gitleaks:allow
  "api.alertmedia.com", // gitleaks:allow
  "api.alexishr.com", // gitleaks:allow
  "api.alloy.co", // gitleaks:allow
  "api.allvoices.co", // gitleaks:allow
  "api.alpaca.markets", // gitleaks:allow
  "api.amadeus.com", // gitleaks:allow
  "api.amplemarket.com", // gitleaks:allow
  "api.anaplan.com", // gitleaks:allow
  "api.anaqua.com", // gitleaks:allow
  "api.angellist.com", // gitleaks:allow
  "api.anomalo.com", // gitleaks:allow
  "api.anrok.com", // gitleaks:allow
  "api.anthropic.com", // gitleaks:allow
  "api.ap3api.com", // gitleaks:allow
  "api.app.preset.io", // gitleaks:allow
  "api.appcircle.io", // gitleaks:allow
  "api.appdynamics.com", // gitleaks:allow
  "api.appfigures.com", // gitleaks:allow
  "api.appfolio.com", // gitleaks:allow
  "api.aptible.com", // gitleaks:allow
  "api.archbee.com", // gitleaks:allow
  "api.argos-ci.com", // gitleaks:allow
  "api.artillery.io", // gitleaks:allow
  "api.asknicely.com", // gitleaks:allow
  "api.assembledhq.com", // gitleaks:allow
  "api.astra.datastax.com", // gitleaks:allow
  "api.astronomer.io", // gitleaks:allow
  "api.atlan.com", // gitleaks:allow
  "api.atlar.com", // gitleaks:allow
  "api.attentivemobile.com", // gitleaks:allow
  "api.auditboard.com", // gitleaks:allow
  "api.authorize.net", // gitleaks:allow
  "api.automationanywhere.cloud", // gitleaks:allow
  "api.availity.com", // gitleaks:allow
  "api.aviator.co", // gitleaks:allow
  "api.avoma.com", // gitleaks:allow
  "api.aweber.com", // gitleaks:allow
  "api.backblazeb2.com", // gitleaks:allow
  "api.balena-cloud.com", // gitleaks:allow
  "api.bamboohr.com", // gitleaks:allow
  "api.bardeen.ai", // gitleaks:allow
  "api.baremetrics.com", // gitleaks:allow
  "api.baserow.io", // gitleaks:allow
  "api.bazaarvoice.com", // gitleaks:allow
  "api.belvo.com", // gitleaks:allow
  "api.benchling.com", // gitleaks:allow
  "api.bettermode.com", // gitleaks:allow
  "api.bexio.com", // gitleaks:allow
  "api.beyondtrustcloud.com", // gitleaks:allow
  "api.bfl.ml", // gitleaks:allow
  "api.bigcartel.com", // gitleaks:allow
  "api.bigid.com", // gitleaks:allow
  "api.bird.com", // gitleaks:allow
  "api.bitmovin.com", // gitleaks:allow
  "api.bitrise.io", // gitleaks:allow
  "api.bitrix24.com", // gitleaks:allow
  "api.bitwarden.com", // gitleaks:allow
  "api.blackline.com", // gitleaks:allow
  "api.bls.gov", // gitleaks:allow
  "api.bluenotary.us", // gitleaks:allow
  "api.blueprismcloud.com", // gitleaks:allow
  "api.boldsign.com", // gitleaks:allow
  "api.boomi.com", // gitleaks:allow
  "api.brandwatch.com", // gitleaks:allow
  "api.breakcold.com", // gitleaks:allow
  "api.breezy.hr", // gitleaks:allow
  "api.bridge.xyz", // gitleaks:allow
  "api.bridgedataoutput.com", // gitleaks:allow
  "api.brightedge.com", // gitleaks:allow
  "api.brivo.com", // gitleaks:allow
  "api.browserstack.com", // gitleaks:allow
  "api.bugsnag.com", // gitleaks:allow
  "api.buildium.com", // gitleaks:allow
  "api.bunny.net", // gitleaks:allow
  "api.businesscentral.dynamics.com", // gitleaks:allow
  "api.buttercms.com", // gitleaks:allow
  "api.butterflymx.com", // gitleaks:allow
  "api.c001.eagleeyenetworks.com", // gitleaks:allow
  "api.cakeequity.com", // gitleaks:allow
  "api.calibreapp.com", // gitleaks:allow
  "api.camunda.io", // gitleaks:allow
  "api.canopyservicing.com", // gitleaks:allow
  "api.canto.com", // gitleaks:allow
  "api.canvasmedical.com", // gitleaks:allow
  "api.cashfree.com", // gitleaks:allow
  "api.cast.ai", // gitleaks:allow
  "api.castordoc.com", // gitleaks:allow
  "api.cc.email", // gitleaks:allow
  "api.celerdata.com", // gitleaks:allow
  "api.census.gov", // gitleaks:allow
  "api.cerebras.ai", // gitleaks:allow
  "api.certn.co", // gitleaks:allow
  "api.chainalysis.com", // gitleaks:allow
  "api.chalk.ai", // gitleaks:allow
  "api.channable.com", // gitleaks:allow
  "api.channeladvisor.com", // gitleaks:allow
  "api.chargify.com", // gitleaks:allow
  "api.charliehr.com", // gitleaks:allow
  "api.charthop.com", // gitleaks:allow
  "api.chartmogul.com", // gitleaks:allow
  "api.checkmk.com", // gitleaks:allow
  "api.checkout.com", // gitleaks:allow
  "api.cherryservers.com", // gitleaks:allow
  "api.chilipiper.com", // gitleaks:allow
  "api.chromatic.com", // gitleaks:allow
  "api.chronosphere.io", // gitleaks:allow
  "api.circle.com", // gitleaks:allow
  "api.civo.com", // gitleaks:allow
  "api.clari.com", // gitleaks:allow
  "api.clarifai.com", // gitleaks:allow
  "api.clarify.ai", // gitleaks:allow
  "api.clearid.io", // gitleaks:allow
  "api.clerk.com", // gitleaks:allow
  "api.clever-cloud.com", // gitleaks:allow
  "api.clever.com", // gitleaks:allow
  "api.clevertap.com", // gitleaks:allow
  "api.cloud.hashicorp.com", // gitleaks:allow
  "api.cloud.materialize.com", // gitleaks:allow
  "api.cloud.risingwave.com", // gitleaks:allow
  "api.cloud.scylladb.com", // gitleaks:allow
  "api.cloud.seqera.io", // gitleaks:allow
  "api.cloud.surrealdb.com", // gitleaks:allow
  "api.cloudant.com", // gitleaks:allow
  "api.cloudbeds.com", // gitleaks:allow
  "api.cloudflare.com", // gitleaks:allow
  "api.cloudsmith.io", // gitleaks:allow
  "api.cloudsploit.com", // gitleaks:allow
  "api.codat.io", // gitleaks:allow
  "api.codeclimate.com", // gitleaks:allow
  "api.codecov.io", // gitleaks:allow
  "api.codemagic.io", // gitleaks:allow
  "api.cohere.com", // gitleaks:allow
  "api.collibra.com", // gitleaks:allow
  "api.column.com", // gitleaks:allow
  "api.complyadvantage.com", // gitleaks:allow
  "api.concordnow.com", // gitleaks:allow
  "api.configcat.com", // gitleaks:allow
  "api.content.tripadvisor.com", // gitleaks:allow
  "api.contentsquare.com", // gitleaks:allow
  "api.contentstack.io", // gitleaks:allow
  "api.contextual.ai", // gitleaks:allow
  "api.contractbook.com", // gitleaks:allow
  "api.convera.com", // gitleaks:allow
  "api.convertflow.com", // gitleaks:allow
  "api.convex.dev", // gitleaks:allow
  "api.copper.com", // gitleaks:allow
  "api.cordial.io", // gitleaks:allow
  "api.coreweave.com", // gitleaks:allow
  "api.cosmicjs.com", // gitleaks:allow
  "api.coupahost.com", // gitleaks:allow
  "api.coursera.org", // gitleaks:allow
  "api.craft.do", // gitleaks:allow
  "api.craft.io", // gitleaks:allow
  "api.createsend.com", // gitleaks:allow
  "api.creatio.com", // gitleaks:allow
  "api.creatomate.com", // gitleaks:allow
  "api.cribl.cloud", // gitleaks:allow
  "api.criteo.com", // gitleaks:allow
  "api.cronofy.com", // gitleaks:allow
  "api.crossref.org", // gitleaks:allow
  "api.crowdstrike.com", // gitleaks:allow
  "api.crunchybridge.com", // gitleaks:allow
  "api.crusoecloud.com", // gitleaks:allow
  "api.csdisco.com", // gitleaks:allow
  "api.cubecloud.dev", // gitleaks:allow
  "api.cubesoftware.com", // gitleaks:allow
  "api.cultureamp.com", // gitleaks:allow
  "api.currencycloud.com", // gitleaks:allow
  "api.currents.dev", // gitleaks:allow
  "api.cyberark.com", // gitleaks:allow
  "api.cyclr.com", // gitleaks:allow
  "api.d-id.com", // gitleaks:allow
  "api.dagger.cloud", // gitleaks:allow
  "api.dagster.cloud", // gitleaks:allow
  "api.daily.co", // gitleaks:allow
  "api.dailymotion.com", // gitleaks:allow
  "api.data-1.use1.tembo.io", // gitleaks:allow
  "api.dataiku.com", // gitleaks:allow
  "api.dayforcehcm.com", // gitleaks:allow
  "api.dealhub.io", // gitleaks:allow
  "api.dealroom.co", // gitleaks:allow
  "api.decodable.co", // gitleaks:allow
  "api.deepinfra.com", // gitleaks:allow
  "api.deepl.com", // gitleaks:allow
  "api.deepseek.com", // gitleaks:allow
  "api.deepsource.io", // gitleaks:allow
  "api.delighted.com", // gitleaks:allow
  "api.delinea.app", // gitleaks:allow
  "api.deltek.com", // gitleaks:allow
  "api.demandbase.com", // gitleaks:allow
  "api.dennemeyer.com", // gitleaks:allow
  "api.depot.dev", // gitleaks:allow
  "api.deputy.com", // gitleaks:allow
  "api.descope.com", // gitleaks:allow
  "api.descript.com", // gitleaks:allow
  "api.deskpro.com", // gitleaks:allow
  "api.devcycle.com", // gitleaks:allow
  "api.developers.kaspr.io", // gitleaks:allow
  "api.devrev.ai", // gitleaks:allow
  "api.dexcom.com", // gitleaks:allow
  "api.dify.ai", // gitleaks:allow
  "api.diligent.com", // gitleaks:allow
  "api.dlocal.com", // gitleaks:allow
  "api.dnanexus.com", // gitleaks:allow
  "api.dns.constellix.com", // gitleaks:allow
  "api.dnsimple.com", // gitleaks:allow
  "api.docebo.com", // gitleaks:allow
  "api.domo.com", // gitleaks:allow
  "api.doodle.com", // gitleaks:allow
  "api.doppler.com", // gitleaks:allow
  "api.dotcom-monitor.com", // gitleaks:allow
  "api.dotmatics.com", // gitleaks:allow
  "api.dremio.cloud", // gitleaks:allow
  "api.duffel.com", // gitleaks:allow
  "api.duosecurity.com", // gitleaks:allow
  "api.dwolla.com", // gitleaks:allow
  "api.dyte.io", // gitleaks:allow
  "api.e2b.dev", // gitleaks:allow
  "api.e2ma.net", // gitleaks:allow
  "api.ean.com", // gitleaks:allow
  "api.ebay.com", // gitleaks:allow
  "api.ecobee.com", // gitleaks:allow
  "api.edgedelta.com", // gitleaks:allow
  "api.ehs.com", // gitleaks:allow
  "api.elabjournal.com", // gitleaks:allow
  "api.elastic-cloud.com", // gitleaks:allow
  "api.elev.io", // gitleaks:allow
  "api.emotive.io", // gitleaks:allow
  "api.emplifi.io", // gitleaks:allow
  "api.enchant.com", // gitleaks:allow
  "api.endorlabs.com", // gitleaks:allow
  "api.env0.com", // gitleaks:allow
  "api.envoy.com", // gitleaks:allow
  "api.epicor.com", // gitleaks:allow
  "api.equinix.com", // gitleaks:allow
  "api.eqvista.com", // gitleaks:allow
  "api.estuary.dev", // gitleaks:allow
  "api.everbridge.net", // gitleaks:allow
  "api.everhour.com", // gitleaks:allow
  "api.evisort.com", // gitleaks:allow
  "api.exotel.com", // gitleaks:allow
  "api.experian.com", // gitleaks:allow
  "api.explo.co", // gitleaks:allow
  "api.exponea.com", // gitleaks:allow
  "api.factorialhr.com", // gitleaks:allow
  "api.factset.com", // gitleaks:allow
  "api.fastly.com", // gitleaks:allow
  "api.fastspring.com", // gitleaks:allow
  "api.fbot.me", // gitleaks:allow
  "api.fda.gov", // gitleaks:allow
  "api.fellow.app", // gitleaks:allow
  "api.fibery.io", // gitleaks:allow
  "api.filevine.io", // gitleaks:allow
  "api.fillout.com", // gitleaks:allow
  "api.fireblocks.io", // gitleaks:allow
  "api.firehydrant.io", // gitleaks:allow
  "api.fireworks.ai", // gitleaks:allow
  "api.fishbowlinventory.com", // gitleaks:allow
  "api.five9.com", // gitleaks:allow
  "api.flagsmith.com", // gitleaks:allow
  "api.flexport.com", // gitleaks:allow
  "api.flightstats.com", // gitleaks:allow
  "api.flipt.io", // gitleaks:allow
  "api.float.com", // gitleaks:allow
  "api.flodesk.com", // gitleaks:allow
  "api.floqast.app", // gitleaks:allow
  "api.flow.microsoft.com", // gitleaks:allow
  "api.flutterwave.com", // gitleaks:allow
  "api.forecast.it", // gitleaks:allow
  "api.forethought.ai", // gitleaks:allow
  "api.formant.io", // gitleaks:allow
  "api.fortnox.se", // gitleaks:allow
  "api.fourkites.com", // gitleaks:allow
  "api.foursquare.com", // gitleaks:allow
  "api.foxglove.dev", // gitleaks:allow
  "api.frame.io", // gitleaks:allow
  "api.freeagent.com", // gitleaks:allow
  "api.freightos.com", // gitleaks:allow
  "api.freshchat.com", // gitleaks:allow
  "api.freshsales.io", // gitleaks:allow
  "api.friendli.ai", // gitleaks:allow
  "api.frill.co", // gitleaks:allow
  "api.fusionauth.io", // gitleaks:allow
  "api.futureagi.com", // gitleaks:allow
  "api.gainsightcloud.com", // gitleaks:allow
  "api.galileo.ai", // gitleaks:allow
  "api.gateway.attomdata.com", // gitleaks:allow
  "api.gatling.io", // gitleaks:allow
  "api.gcore.com", // gitleaks:allow
  "api.geckoboard.com", // gitleaks:allow
  "api.gem.com", // gitleaks:allow
  "api.getbenepass.com", // gitleaks:allow
  "api.getcircuit.com", // gitleaks:allow
  "api.getcortexapp.com", // gitleaks:allow
  "api.getdrip.com", // gitleaks:allow
  "api.getguru.com", // gitleaks:allow
  "api.gethealthie.com", // gitleaks:allow
  "api.getlago.com", // gitleaks:allow
  "api.getport.io", // gitleaks:allow
  "api.getresponse.com", // gitleaks:allow
  "api.getrewardful.com", // gitleaks:allow
  "api.getsphere.com", // gitleaks:allow
  "api.gettyimages.com", // gitleaks:allow
  "api.getzep.com", // gitleaks:allow
  "api.ghostinspector.com", // gitleaks:allow
  "api.gitpod.io", // gitleaks:allow
  "api.gladia.io", // gitleaks:allow
  "api.gladly.com", // gitleaks:allow
  "api.glassbox.com", // gitleaks:allow
  "api.glean.com", // gitleaks:allow
  "api.global-e.com", // gitleaks:allow
  "api.goabstract.com", // gitleaks:allow
  "api.goethena.com", // gitleaks:allow
  "api.golioth.io", // gitleaks:allow
  "api.gomotive.com", // gitleaks:allow
  "api.gooddata.com", // gitleaks:allow
  "api.goodhire.com", // gitleaks:allow
  "api.goodtime.io", // gitleaks:allow
  "api.goskope.com", // gitleaks:allow
  "api.goto.com", // gitleaks:allow
  "api.gr4vy.app", // gitleaks:allow
  "api.graphite.dev", // gitleaks:allow
  "api.grasshopper.com", // gitleaks:allow
  "api.gravitee.io", // gitleaks:allow
  "api.graylog.cloud", // gitleaks:allow
  "api.greatexpectations.io", // gitleaks:allow
  "api.greynoise.io", // gitleaks:allow
  "api.groovehq.com", // gitleaks:allow
  "api.groq.com", // gitleaks:allow
  "api.grouparoo.com", // gitleaks:allow
  "api.growave.io", // gitleaks:allow
  "api.growthbook.io", // gitleaks:allow
  "api.gtreasury.com", // gitleaks:allow
  "api.gumloop.com", // gitleaks:allow
  "api.gupshup.io", // gitleaks:allow
  "api.happyfox.com", // gitleaks:allow
  "api.harvestapp.com", // gitleaks:allow
  "api.healthgorilla.com", // gitleaks:allow
  "api.height.app", // gitleaks:allow
  "api.helicone.ai", // gitleaks:allow
  "api.hellosign.com", // gitleaks:allow
  "api.helpcrunch.com", // gitleaks:allow
  "api.helpjuice.com", // gitleaks:allow
  "api.helprace.com", // gitleaks:allow
  "api.helpshift.com", // gitleaks:allow
  "api.helpspace.com", // gitleaks:allow
  "api.heroku.com", // gitleaks:allow
  "api.hetzner.cloud", // gitleaks:allow
  "api.highlight.io", // gitleaks:allow
  "api.highradius.com", // gitleaks:allow
  "api.highspot.com", // gitleaks:allow
  "api.hightouch.com", // gitleaks:allow
  "api.hireright.com", // gitleaks:allow
  "api.hiverhq.com", // gitleaks:allow
  "api.hostaway.com", // gitleaks:allow
  "api.hotjar.io", // gitleaks:allow
  "api.humanapi.co", // gitleaks:allow
  "api.humanitec.io", // gitleaks:allow
  "api.humanloop.com", // gitleaks:allow
  "api.hume.ai", // gitleaks:allow
  "api.hunters.security", // gitleaks:allow
  "api.hyperdx.io", // gitleaks:allow
  "api.hyperproof.app", // gitleaks:allow
  "api.ibkr.com", // gitleaks:allow
  "api.icertis.com", // gitleaks:allow
  "api.icims.com", // gitleaks:allow
  "api.identitynow.com", // gitleaks:allow
  "api.ideogram.ai", // gitleaks:allow
  "api.ifs.cloud", // gitleaks:allow
  "api.ilert.com", // gitleaks:allow
  "api.imagekit.io", // gitleaks:allow
  "api.imgix.com", // gitleaks:allow
  "api.immuta.com", // gitleaks:allow
  "api.impact.com", // gitleaks:allow
  "api.increase.com", // gitleaks:allow
  "api.infobip.com", // gitleaks:allow
  "api.infusionsoft.com", // gitleaks:allow
  "api.inorbit.ai", // gitleaks:allow
  "api.instana.io", // gitleaks:allow
  "api.instantdb.com", // gitleaks:allow
  "api.instapage.com", // gitleaks:allow
  "api.instatus.com", // gitleaks:allow
  "api.integrately.com", // gitleaks:allow
  "api.integrator.io", // gitleaks:allow
  "api.intelex.com", // gitleaks:allow
  "api.ionos.com", // gitleaks:allow
  "api.iterable.com", // gitleaks:allow
  "api.jbhunt.com", // gitleaks:allow
  "api.jedox.com", // gitleaks:allow
  "api.jfrog.io", // gitleaks:allow
  "api.jirav.com", // gitleaks:allow
  "api.jitterbit.com", // gitleaks:allow
  "api.jobvite.com", // gitleaks:allow
  "api.joincandidhealth.com", // gitleaks:allow
  "api.joinforma.com", // gitleaks:allow
  "api.joinhomebase.com", // gitleaks:allow
  "api.june.so", // gitleaks:allow
  "api.junipersquare.com", // gitleaks:allow
  "api.juro.com", // gitleaks:allow
  "api.justcall.io", // gitleaks:allow
  "api.justworks.com", // gitleaks:allow
  "api.jwplayer.com", // gitleaks:allow
  "api.k6.io", // gitleaks:allow
  "api.kaleyra.io", // gitleaks:allow
  "api.kastle.com", // gitleaks:allow
  "api.katanamrp.com", // gitleaks:allow
  "api.kayako.com", // gitleaks:allow
  "api.kestra.io", // gitleaks:allow
  "api.keycdn.com", // gitleaks:allow
  "api.khoros.com", // gitleaks:allow
  "api.kisi.io", // gitleaks:allow
  "api.kissflow.com", // gitleaks:allow
  "api.klarna.com", // gitleaks:allow
  "api.kobiton.com", // gitleaks:allow
  "api.kombo.dev", // gitleaks:allow
  "api.kommo.com", // gitleaks:allow
  "api.kubecost.com", // gitleaks:allow
  "api.kubit.ai", // gitleaks:allow
  "api.kyriba.com", // gitleaks:allow
  "api.labelbox.com", // gitleaks:allow
  "api.lacework.net", // gitleaks:allow
  "api.lakefs.cloud", // gitleaks:allow
  "api.lambdatest.com", // gitleaks:allow
  "api.latch.bio", // gitleaks:allow
  "api.later.com", // gitleaks:allow
  "api.latticehq.com", // gitleaks:allow
  "api.leadpages.io", // gitleaks:allow
  "api.leandata.com", // gitleaks:allow
  "api.leapsome.com", // gitleaks:allow
  "api.ledgy.com", // gitleaks:allow
  "api.lemonsqueezy.com", // gitleaks:allow
  "api.lepton.ai", // gitleaks:allow
  "api.lessannoyingcrm.com", // gitleaks:allow
  "api.lever.co", // gitleaks:allow
  "api.lexoffice.io", // gitleaks:allow
  "api.lightspeedapp.com", // gitleaks:allow
  "api.lindy.ai", // gitleaks:allow
  "api.linkedin.com", // gitleaks:allow
  "api.linksquares.com", // gitleaks:allow
  "api.linode.com", // gitleaks:allow
  "api.lithic.com", // gitleaks:allow
  "api.liveagent.com", // gitleaks:allow
  "api.loadninja.com", // gitleaks:allow
  "api.localyze.com", // gitleaks:allow
  "api.loft.sh", // gitleaks:allow
  "api.logicgate.com", // gitleaks:allow
  "api.logicmonitor.com", // gitleaks:allow
  "api.logikcull.com", // gitleaks:allow
  "api.logrocket.com", // gitleaks:allow
  "api.looker.com", // gitleaks:allow
  "api.loom.com", // gitleaks:allow
  "api.loopreturns.com", // gitleaks:allow
  "api.lottiefiles.com", // gitleaks:allow
  "api.loyaltylion.com", // gitleaks:allow
  "api.lumalabs.ai", // gitleaks:allow
  "api.luzmo.com", // gitleaks:allow
  "api.m3ter.com", // gitleaks:allow
  "api.mabl.com", // gitleaks:allow
  "api.machines.dev", // gitleaks:allow
  "api.macropoint.com", // gitleaks:allow
  "api.maersk.com", // gitleaks:allow
  "api.mage.ai", // gitleaks:allow
  "api.magento.com", // gitleaks:allow
  "api.mailersend.com", // gitleaks:allow
  "api.majestic.com", // gitleaks:allow
  "api.malbek.io", // gitleaks:allow
  "api.mambu.com", // gitleaks:allow
  "api.manh.com", // gitleaks:allow
  "api.marketintelligence.spglobal.com", // gitleaks:allow
  "api.marketo.com", // gitleaks:allow
  "api.matillion.com", // gitleaks:allow
  "api.matomo.cloud", // gitleaks:allow
  "api.matterport.com", // gitleaks:allow
  "api.mdsol.com", // gitleaks:allow
  "api.medallia.com", // gitleaks:allow
  "api.medium.com", // gitleaks:allow
  "api.medplum.com", // gitleaks:allow
  "api.meetcampfire.com", // gitleaks:allow
  "api.meethue.com", // gitleaks:allow
  "api.meilisearch.com", // gitleaks:allow
  "api.meltano.com", // gitleaks:allow
  "api.meltwater.com", // gitleaks:allow
  "api.memfault.com", // gitleaks:allow
  "api.mention.net", // gitleaks:allow
  "api.mercadolibre.com", // gitleaks:allow
  "api.mercadopago.com", // gitleaks:allow
  "api.merchants.zalando.com", // gitleaks:allow
  "api.merge.dev", // gitleaks:allow
  "api.mergify.com", // gitleaks:allow
  "api.metaplane.dev", // gitleaks:allow
  "api.metronome.com", // gitleaks:allow
  "api.mews.com", // gitleaks:allow
  "api.mezmo.com", // gitleaks:allow
  "api.middesk.com", // gitleaks:allow
  "api.mightynetworks.com", // gitleaks:allow
  "api.mindee.net", // gitleaks:allow
  "api.mirakl.net", // gitleaks:allow
  "api.mirror.xyz", // gitleaks:allow
  "api.mixedbread.ai", // gitleaks:allow
  "api.modal.com", // gitleaks:allow
  "api.modjo.ai", // gitleaks:allow
  "api.moosend.com", // gitleaks:allow
  "api.moov.io", // gitleaks:allow
  "api.mosaic.tech", // gitleaks:allow
  "api.mx.com", // gitleaks:allow
  "api.myob.com", // gitleaks:allow
  "api.mypurecloud.com", // gitleaks:allow
  "api.n8n.cloud", // gitleaks:allow
  "api.na1.adobesign.com", // gitleaks:allow
  "api.na1.insightly.com", // gitleaks:allow
  "api.nabucasa.com", // gitleaks:allow
  "api.namecheap.com", // gitleaks:allow
  "api.namely.com", // gitleaks:allow
  "api.navan.com", // gitleaks:allow
  "api.navisphere.com", // gitleaks:allow
  "api.nebius.cloud", // gitleaks:allow
  "api.neo4j.io", // gitleaks:allow
  "api.nexmo.com", // gitleaks:allow
  "api.nextiva.com", // gitleaks:allow
  "api.nhost.io", // gitleaks:allow
  "api.nilus.com", // gitleaks:allow
  "api.nocrm.io", // gitleaks:allow
  "api.nooks.ai", // gitleaks:allow
  "api.northbeam.io", // gitleaks:allow
  "api.notefile.net", // gitleaks:allow
  "api.novu.co", // gitleaks:allow
  "api.nsone.net", // gitleaks:allow
  "api.nuclino.com", // gitleaks:allow
  "api.nuix.com", // gitleaks:allow
  "api.numeric.io", // gitleaks:allow
  "api.octopus.app", // gitleaks:allow
  "api.odoo.com", // gitleaks:allow
  "api.okendo.io", // gitleaks:allow
  "api.olark.com", // gitleaks:allow
  "api.omniapp.co", // gitleaks:allow
  "api.oncehub.com", // gitleaks:allow
  "api.onesignal.com", // gitleaks:allow
  "api.onomondo.com", // gitleaks:allow
  "api.onsolve.com", // gitleaks:allow
  "api.open-metadata.org", // gitleaks:allow
  "api.openalex.org", // gitleaks:allow
  "api.openpath.com", // gitleaks:allow
  "api.openphone.com", // gitleaks:allow
  "api.opsgenie.com", // gitleaks:allow
  "api.opslevel.com", // gitleaks:allow
  "api.optimizely.com", // gitleaks:allow
  "api.optimoroute.com", // gitleaks:allow
  "api.origamirisk.com", // gitleaks:allow
  "api.orum.com", // gitleaks:allow
  "api.osano.com", // gitleaks:allow
  "api.otter.ai", // gitleaks:allow
  "api.ouraring.com", // gitleaks:allow
  "api.outbrain.com", // gitleaks:allow
  "api.outreach.io", // gitleaks:allow
  "api.oysterhr.com", // gitleaks:allow
  "api.paessler.com", // gitleaks:allow
  "api.pandadoc.com", // gitleaks:allow
  "api.pandium.com", // gitleaks:allow
  "api.papayaglobal.com", // gitleaks:allow
  "api.paperform.co", // gitleaks:allow
  "api.particle.io", // gitleaks:allow
  "api.particlehealth.com", // gitleaks:allow
  "api.partnerize.com", // gitleaks:allow
  "api.patronus.ai", // gitleaks:allow
  "api.pave.com", // gitleaks:allow
  "api.paychex.com", // gitleaks:allow
  "api.payhawk.com", // gitleaks:allow
  "api.paylocity.com", // gitleaks:allow
  "api.payoneer.com", // gitleaks:allow
  "api.payrix.com", // gitleaks:allow
  "api.paystack.co", // gitleaks:allow
  "api.persuit.com", // gitleaks:allow
  "api.phoenixnap.com", // gitleaks:allow
  "api.pika.art", // gitleaks:allow
  "api.pingdom.com", // gitleaks:allow
  "api.pingone.com", // gitleaks:allow
  "api.pinpointhq.com", // gitleaks:allow
  "api.pinterest.com", // gitleaks:allow
  "api.pipedream.com", // gitleaks:allow
  "api.pipefy.com", // gitleaks:allow
  "api.pitchbook.com", // gitleaks:allow
  "api.planet.com", // gitleaks:allow
  "api.planful.com", // gitleaks:allow
  "api.planoly.com", // gitleaks:allow
  "api.platform.athenahealth.com", // gitleaks:allow
  "api.platform.sabre.com", // gitleaks:allow
  "api.platform.sh", // gitleaks:allow
  "api.play.ht", // gitleaks:allow
  "api.podio.com", // gitleaks:allow
  "api.polygon.io", // gitleaks:allow
  "api.porkbun.com", // gitleaks:allow
  "api.portable.io", // gitleaks:allow
  "api.portainer.io", // gitleaks:allow
  "api.portkey.ai", // gitleaks:allow
  "api.postmarkapp.com", // gitleaks:allow
  "api.postscript.io", // gitleaks:allow
  "api.powerbi.com", // gitleaks:allow
  "api.practitest.com", // gitleaks:allow
  "api.precoro.com", // gitleaks:allow
  "api.prefect.cloud", // gitleaks:allow
  "api.preqin.com", // gitleaks:allow
  "api.prestashop.com", // gitleaks:allow
  "api.primer.io", // gitleaks:allow
  "api.print.io", // gitleaks:allow
  "api.printful.com", // gitleaks:allow
  "api.prismacloud.io", // gitleaks:allow
  "api.procore.com", // gitleaks:allow
  "api.procurify.com", // gitleaks:allow
  "api.promptlayer.com", // gitleaks:allow
  "api.prophecy.io", // gitleaks:allow
  "api.proposify.com", // gitleaks:allow
  "api.proprofsdesk.com", // gitleaks:allow
  "api.qase.io", // gitleaks:allow
  "api.qlikcloud.com", // gitleaks:allow
  "api.qovery.com", // gitleaks:allow
  "api.quartzy.com", // gitleaks:allow
  "api.qwilr.com", // gitleaks:allow
  "api.radar.io", // gitleaks:allow
  "api.ragie.ai", // gitleaks:allow
  "api.raindrop.io", // gitleaks:allow
  "api.rancher.io", // gitleaks:allow
  "api.rapyd.net", // gitleaks:allow
  "api.raygun.com", // gitleaks:allow
  "api.reamaze.io", // gitleaks:allow
  "api.rechargeapps.com", // gitleaks:allow
  "api.recordedfuture.com", // gitleaks:allow
  "api.recruitee.com", // gitleaks:allow
  "api.redislabs.com", // gitleaks:allow
  "api.redoxengine.com", // gitleaks:allow
  "api.reflect.run", // gitleaks:allow
  "api.relay.app", // gitleaks:allow
  "api.relevanceai.com", // gitleaks:allow
  "api.remotion.dev", // gitleaks:allow
  "api.remove.bg", // gitleaks:allow
  "api.rentcast.io", // gitleaks:allow
  "api.resumatorapi.com", // gitleaks:allow
  "api.returngo.ai", // gitleaks:allow
  "api.rev.ai", // gitleaks:allow
  "api.revelup.com", // gitleaks:allow
  "api.rho.co", // gitleaks:allow
  "api.richpanel.com", // gitleaks:allow
  "api.rive.app", // gitleaks:allow
  "api.rms.rakuten.co.jp", // gitleaks:allow
  "api.robinpowered.com", // gitleaks:allow
  "api.roboflow.com", // gitleaks:allow
  "api.rocketreach.co", // gitleaks:allow
  "api.rollbar.com", // gitleaks:allow
  "api.route.com", // gitleaks:allow
  "api.routific.com", // gitleaks:allow
  "api.rows.com", // gitleaks:allow
  "api.runn.io", // gitleaks:allow
  "api.runpanther.io", // gitleaks:allow
  "api.runway.com", // gitleaks:allow
  "api.runway.team", // gitleaks:allow
  "api.s.unit.sh", // gitleaks:allow
  "api.safetyculture.io", // gitleaks:allow
  "api.sailthru.com", // gitleaks:allow
  "api.salesflare.com", // gitleaks:allow
  "api.salesloft.com", // gitleaks:allow
  "api.salt.security", // gitleaks:allow
  "api.saltoks.com", // gitleaks:allow
  "api.sam.gov", // gitleaks:allow
  "api.sambanova.ai", // gitleaks:allow
  "api.samsara.com", // gitleaks:allow
  "api.sardine.ai", // gitleaks:allow
  "api.savvycal.com", // gitleaks:allow
  "api.sbgenomics.com", // gitleaks:allow
  "api.scale.com", // gitleaks:allow
  "api.scaleway.com", // gitleaks:allow
  "api.scalr.io", // gitleaks:allow
  "api.secoda.co", // gitleaks:allow
  "api.secureframe.com", // gitleaks:allow
  "api.security.microsoft.com", // gitleaks:allow
  "api.segment.io", // gitleaks:allow
  "api.seismic.com", // gitleaks:allow
  "api.selectstar.com", // gitleaks:allow
  "api.semaphoreci.com", // gitleaks:allow
  "api.sendbird.com", // gitleaks:allow
  "api.sendible.com", // gitleaks:allow
  "api.sendpulse.com", // gitleaks:allow
  "api.sensortower.com", // gitleaks:allow
  "api.sequr.io", // gitleaks:allow
  "api.services.mimecast.com", // gitleaks:allow
  "api.shareworks.com", // gitleaks:allow
  "api.shipbob.com", // gitleaks:allow
  "api.shopware.com", // gitleaks:allow
  "api.short.io", // gitleaks:allow
  "api.shotstack.io", // gitleaks:allow
  "api.showpad.com", // gitleaks:allow
  "api.shutterstock.com", // gitleaks:allow
  "api.sift.com", // gitleaks:allow
  "api.signalwire.com", // gitleaks:allow
  "api.signnow.com", // gitleaks:allow
  "api.signoz.io", // gitleaks:allow
  "api.simplepractice.com", // gitleaks:allow
  "api.singlestore.com", // gitleaks:allow
  "api.singular.net", // gitleaks:allow
  "api.sirion.ai", // gitleaks:allow
  "api.sisense.com", // gitleaks:allow
  "api.sketch.com", // gitleaks:allow
  "api.sketchfab.com", // gitleaks:allow
  "api.skio.com", // gitleaks:allow
  "api.skydio.com", // gitleaks:allow
  "api.skysql.com", // gitleaks:allow
  "api.skywatch.co", // gitleaks:allow
  "api.slab.com", // gitleaks:allow
  "api.slash.com", // gitleaks:allow
  "api.sleekplan.com", // gitleaks:allow
  "api.slite.com", // gitleaks:allow
  "api.smartcar.com", // gitleaks:allow
  "api.smartrecruiters.com", // gitleaks:allow
  "api.smile.io", // gitleaks:allow
  "api.smtp2go.com", // gitleaks:allow
  "api.snov.io", // gitleaks:allow
  "api.snyk.io", // gitleaks:allow
  "api.socialbee.com", // gitleaks:allow
  "api.sonatype.com", // gitleaks:allow
  "api.soracom.io", // gitleaks:allow
  "api.soundcloud.com", // gitleaks:allow
  "api.spacelift.io", // gitleaks:allow
  "api.sparkpost.com", // gitleaks:allow
  "api.speedcurve.com", // gitleaks:allow
  "api.spike.sh", // gitleaks:allow
  "api.spline.design", // gitleaks:allow
  "api.split.io", // gitleaks:allow
  "api.spotdraft.com", // gitleaks:allow
  "api.spotnana.com", // gitleaks:allow
  "api.sprinto.com", // gitleaks:allow
  "api.sproutsocial.com", // gitleaks:allow
  "api.squadcast.com", // gitleaks:allow
  "api.squarespace.com", // gitleaks:allow
  "api.stability.ai", // gitleaks:allow
  "api.stampli.com", // gitleaks:allow
  "api.stamps.com", // gitleaks:allow
  "api.starburst.io", // gitleaks:allow
  "api.status.io", // gitleaks:allow
  "api.statuscake.com", // gitleaks:allow
  "api.statuspage.io", // gitleaks:allow
  "api.stitchdata.com", // gitleaks:allow
  "api.stlouisfed.org", // gitleaks:allow
  "api.strapi.io", // gitleaks:allow
  "api.streak.com", // gitleaks:allow
  "api.striim.com", // gitleaks:allow
  "api.stytch.com", // gitleaks:allow
  "api.successfactors.com", // gitleaks:allow
  "api.sugarcrm.com", // gitleaks:allow
  "api.sumologic.com", // gitleaks:allow
  "api.supportbee.com", // gitleaks:allow
  "api.surescripts.com", // gitleaks:allow
  "api.surveymonkey.com", // gitleaks:allow
  "api.swaggerhub.com", // gitleaks:allow
  "api.swell.store", // gitleaks:allow
  "api.swiftlane.com", // gitleaks:allow
  "api.swipedon.com", // gitleaks:allow
  "api.swymrelay.com", // gitleaks:allow
  "api.synthesia.io", // gitleaks:allow
  "api.tailscale.com", // gitleaks:allow
  "api.talkdeskapp.com", // gitleaks:allow
  "api.talkwalker.com", // gitleaks:allow
  "api.tawk.to", // gitleaks:allow
  "api.taxjar.com", // gitleaks:allow
  "api.teamcity.jetbrains.com", // gitleaks:allow
  "api.teamtailor.com", // gitleaks:allow
  "api.teamwork.com", // gitleaks:allow
  "api.tecton.ai", // gitleaks:allow
  "api.telegram.org", // gitleaks:allow
  "api.tequila.kiwi.com", // gitleaks:allow
  "api.terminal49.com", // gitleaks:allow
  "api.tesorio.com", // gitleaks:allow
  "api.testingbot.com", // gitleaks:allow
  "api.testmo.net", // gitleaks:allow
  "api.testrail.io", // gitleaks:allow
  "api.tetrascience.com", // gitleaks:allow
  "api.thetradedesk.com", // gitleaks:allow
  "api.thinkific.com", // gitleaks:allow
  "api.thousandeyes.com", // gitleaks:allow
  "api.tidbcloud.com", // gitleaks:allow
  "api.tidio.com", // gitleaks:allow
  "api.tigrisdata.cloud", // gitleaks:allow
  "api.timelyapp.com", // gitleaks:allow
  "api.tines.com", // gitleaks:allow
  "api.tink.com", // gitleaks:allow
  "api.together.xyz", // gitleaks:allow
  "api.tomorrow.io", // gitleaks:allow
  "api.tomtom.com", // gitleaks:allow
  "api.torq.io", // gitleaks:allow
  "api.totango.com", // gitleaks:allow
  "api.track.toggl.com", // gitleaks:allow
  "api.tractionguest.com", // gitleaks:allow
  "api.transcend.io", // gitleaks:allow
  "api.transistor.fm", // gitleaks:allow
  "api.travis-ci.com", // gitleaks:allow
  "api.tray.io", // gitleaks:allow
  "api.treasuryprime.com", // gitleaks:allow
  "api.trieve.ai", // gitleaks:allow
  "api.trigger.dev", // gitleaks:allow
  "api.triplewhale.com", // gitleaks:allow
  "api.trmlabs.com", // gitleaks:allow
  "api.trovata.io", // gitleaks:allow
  "api.truelayer.com", // gitleaks:allow
  "api.truepill.com", // gitleaks:allow
  "api.trustarc.com", // gitleaks:allow
  "api.trustpilot.com", // gitleaks:allow
  "api.tryfinch.com", // gitleaks:allow
  "api.tryterra.co", // gitleaks:allow
  "api.tryvital.io", // gitleaks:allow
  "api.turbopuffer.com", // gitleaks:allow
  "api.twelvedata.com", // gitleaks:allow
  "api.twenty.com", // gitleaks:allow
  "api.twilio.com", // gitleaks:allow
  "api.twistbioscience.com", // gitleaks:allow
  "api.twitch.tv", // gitleaks:allow
  "api.uber.com", // gitleaks:allow
  "api.uberfreight.com", // gitleaks:allow
  "api.ujet.co", // gitleaks:allow
  "api.unstructuredapp.io", // gitleaks:allow
  "api.up42.com", // gitleaks:allow
  "api.upbound.io", // gitleaks:allow
  "api.upcloud.com", // gitleaks:allow
  "api.uploadcare.com", // gitleaks:allow
  "api.upsun.com", // gitleaks:allow
  "api.uptrace.dev", // gitleaks:allow
  "api.us-central1.gcp.commercetools.com", // gitleaks:allow
  "api.us-west-1.saucelabs.com", // gitleaks:allow
  "api.us-west-2.aws.dash0.com", // gitleaks:allow
  "api.us-west.exabeam.cloud", // gitleaks:allow
  "api.us.nylas.com", // gitleaks:allow
  "api.us.onelogin.com", // gitleaks:allow
  "api.us.onfido.com", // gitleaks:allow
  "api.us.orcasecurity.io", // gitleaks:allow
  "api.us.sterlingcheck.app", // gitleaks:allow
  "api.us1.app.wiz.io", // gitleaks:allow
  "api.us1.signalfx.com", // gitleaks:allow
  "api.usefathom.com", // gitleaks:allow
  "api.usemultiplier.com", // gitleaks:allow
  "api.uservoice.com", // gitleaks:allow
  "api.uvdesk.com", // gitleaks:allow
  "api.va.landing.ai", // gitleaks:allow
  "api.vanillaforums.com", // gitleaks:allow
  "api.vault.netvoyage.com", // gitleaks:allow
  "api.vault.thoughtmachine.net", // gitleaks:allow
  "api.vectara.io", // gitleaks:allow
  "api.velocityglobal.com", // gitleaks:allow
  "api.veracode.com", // gitleaks:allow
  "api.verkada.com", // gitleaks:allow
  "api.vertexsmb.com", // gitleaks:allow
  "api.veryfi.com", // gitleaks:allow
  "api.vespa-cloud.com", // gitleaks:allow
  "api.victoriametrics.cloud", // gitleaks:allow
  "api.victorops.com", // gitleaks:allow
  "api.vidyard.com", // gitleaks:allow
  "api.vimeo.com", // gitleaks:allow
  "api.volusion.com", // gitleaks:allow
  "api.vouch.us", // gitleaks:allow
  "api.voyageai.com", // gitleaks:allow
  "api.vtex.com", // gitleaks:allow
  "api.vultr.com", // gitleaks:allow
  "api.what3words.com", // gitleaks:allow
  "api.whereby.dev", // gitleaks:allow
  "api.wistia.com", // gitleaks:allow
  "api.woodpecker.co", // gitleaks:allow
  "api.workday.com", // gitleaks:allow
  "api.worldbank.org", // gitleaks:allow
  "api.writer.com", // gitleaks:allow
  "api.x.ai", // gitleaks:allow
  "api.xdr.us.paloaltonetworks.com", // gitleaks:allow
  "api.xendit.co", // gitleaks:allow
  "api.xmatters.com", // gitleaks:allow
  "api.yapily.com", // gitleaks:allow
  "api.yardi.com", // gitleaks:allow
  "api.yotpo.com", // gitleaks:allow
  "api.yousign.app", // gitleaks:allow
  "api.zabbix.com", // gitleaks:allow
  "api.zeabur.com", // gitleaks:allow
  "api.zenhub.com", // gitleaks:allow
  "api.zephyrscale.smartbear.com", // gitleaks:allow
  "api.zeplin.dev", // gitleaks:allow
  "api.ziphq.com", // gitleaks:allow
  "api.zocdoc.com", // gitleaks:allow
  "api.zusapi.com", // gitleaks:allow
  "api.zyte.com", // gitleaks:allow
  "api2-us-west-2.insided.com", // gitleaks:allow
  "api2.arduino.cc", // gitleaks:allow
  "api2.branch.io", // gitleaks:allow
  "api2.rhombussystems.com", // gitleaks:allow
  "api2.sprinklr.com", // gitleaks:allow
  "api2.transloadit.com", // gitleaks:allow
  "apig.kixie.com", // gitleaks:allow
  "apigee.googleapis.com", // gitleaks:allow
  "apigw.changehealthcare.com", // gitleaks:allow
  "apihub.document360.io", // gitleaks:allow
  "apirest.3dcart.com", // gitleaks:allow
  "apis.fedex.com", // gitleaks:allow
  "apis.paycor.com", // gitleaks:allow
  "apis.usps.com", // gitleaks:allow
  "app.aikido.dev",
  "app.amberflo.io",
  "app.appsmith.com",
  "app.bigeye.com",
  "app.buildbuddy.io",
  "app.circle.so",
  "app.clio.com",
  "app.coalesce.io",
  "app.codacy.com",
  "app.codesignal.com",
  "app.codility.com",
  "app.cognism.com",
  "app.coolify.io",
  "app.daytona.io",
  "app.drchrono.com",
  "app.ecwid.com",
  "app.elationemr.com",
  "app.erpnext.com",
  "app.frontify.com",
  "app.getcensus.com",
  "app.getoutline.com",
  "app.glitchtip.com",
  "app.harness.io",
  "app.hatchet.run",
  "app.humaans.io",
  "app.infisical.com",
  "app.klipfolio.com",
  "app.koyeb.com",
  "app.lightdash.cloud",
  "app.maestroqa.com",
  "app.metricool.com",
  "app.mode.com",
  "app.moderntreasury.com",
  "app.mojohelpdesk.com",
  "app.nanonets.com",
  "app.netdata.cloud",
  "app.nimble.com",
  "app.nocodb.com",
  "app.nutshell.com",
  "app.onepagecrm.com",
  "app.onetrust.com",
  "app.pennylane.com",
  "app.perfectomobile.com",
  "app.polytomic.com",
  "app.practicepanther.com",
  "app.prismatic.io",
  "app.publer.io",
  "app.rainforestqa.com",
  "app.redash.io",
  "app.regrid.com",
  "app.salsify.com",
  "app.securiti.ai",
  "app.skuvault.com",
  "app.smartsuite.com",
  "app.terrateam.io",
  "app.testiny.io",
  "app.tettra.co",
  "app.unleash-hosted.com",
  "app.viam.com",
  "app.vwo.com",
  "app.windmill.dev",
  "asr.api.speechmatics.com", // gitleaks:allow
  "ast.checkmarx.net",
  "automate.adjust.com",
  "aws-api.sigmacomputing.com", // gitleaks:allow
  "b1.sap.com",
  "backstage.taboola.com",
  "batch.us-east-1.amazonaws.com",
  "bigtableadmin.googleapis.com", // gitleaks:allow
  "bitpay.com",
  "blynk.cloud",
  "brandfolder.com",
  "bsky.social",
  "builder.io",
  "bump.sh",
  "business-api.tiktok.com", // gitleaks:allow
  "campaign.api.bingads.microsoft.com", // gitleaks:allow
  "canny.io",
  "canvas.instructure.com",
  "cc-api.adobe.io", // gitleaks:allow
  "cdn-api.syteapi.com", // gitleaks:allow
  "cdn.emnify.net",
  "chat.googleapis.com", // gitleaks:allow
  "chat.stream-io-api.com", // gitleaks:allow
  "chorus.ai",
  "chronicle.googleapis.com", // gitleaks:allow
  "ci.concourse-ci.org",
  "ci.woodpecker-ci.org",
  "classroom.googleapis.com", // gitleaks:allow
  "client-api.us.fieldwire.com", // gitleaks:allow
  "clinicaltrials.gov",
  "clipdrop-api.co", // gitleaks:allow
  "cloud-api.livekit.io", // gitleaks:allow
  "cloud.acquia.com",
  "cloud.activepieces.com",
  "cloud.appwrite.io",
  "cloud.arangodb.com",
  "cloud.cypress.io",
  "cloud.dgraph.io",
  "cloud.drone.io",
  "cloud.lambdalabs.com",
  "cloud.leonardo.ai",
  "cloud.nx.app",
  "cloud.questdb.io",
  "cloud.robocorp.com",
  "cloud.seatable.io",
  "cloud.soda.io",
  "cloud.temporal.io",
  "cloud.tenable.com",
  "cloud.uipath.com",
  "cloud.yugabyte.com",
  "cloudapi.cloud.couchbase.com", // gitleaks:allow
  "cloudformation.us-east-1.amazonaws.com",
  "cloudfront.amazonaws.com",
  "cloudimanage.com",
  "cms.api.brightcove.com", // gitleaks:allow
  "community.khoros.com",
  "compute.googleapis.com", // gitleaks:allow
  "connect.getseam.com",
  "connect.ifttt.com",
  "connect.pabbly.com",
  "connect.roadie.com",
  "connection.keboola.com",
  "console.cloud.timescale.com",
  "console.cratedb.cloud",
  "console.helium.com",
  "console.min.io",
  "console.rivery.io",
  "console.snowplowanalytics.com",
  "console.vast.ai",
  "container.googleapis.com", // gitleaks:allow
  "core-api.uk.plain.com", // gitleaks:allow
  "core.spreedly.com",
  "coreapps.congacloud.com",
  "coveralls.io",
  "customtypes.prismic.io",
  "dashboard.getporter.dev",
  "dashboard.hologram.io",
  "data-api.survicate.com", // gitleaks:allow
  "database.us-ashburn-1.oraclecloud.com",
  "dataops.nexla.io",
  "dataservice.accuweather.com",
  "demandapi.booking.com", // gitleaks:allow
  "desk.zoho.com",
  "dev.dixa.io",
  "dev.slicktext.com",
  "dev.zuplo.com",
  "developer-api.bringg.com", // gitleaks:allow
  "developer.anthology.com",
  "developer.api.autodesk.com", // gitleaks:allow
  "developer.orkescloud.com",
  "developers.teachable.com",
  "dialpad.com",
  "docs.getgrist.com",
  "driftapi.com", // gitleaks:allow
  "dy-api.com", // gitleaks:allow
  "dynamodb.us-east-1.amazonaws.com",
  "ec2.us-east-1.amazonaws.com",
  "ecs.aliyuncs.com",
  "ecs.us-east-1.amazonaws.com",
  "eks.us-east-1.amazonaws.com",
  "elastic.snaplogic.com",
  "elasticache.us-east-1.amazonaws.com",
  "elasticfilesystem.us-east-1.amazonaws.com",
  "elis.rossum.ai",
  "embedded.runalloy.com",
  "enode-api.production.enode.io", // gitleaks:allow
  "eppo.cloud",
  "erp.operations.dynamics.com",
  "es.us-east-1.amazonaws.com",
  "eu-ext.linnworks.net",
  "eu.api.ovh.com", // gitleaks:allow
  "eu1.cloud.thethings.network",
  "eutils.ncbi.nlm.nih.gov",
  "events.1password.com",
  "events.us-east-1.amazonaws.com",
  "express.api.dhl.com", // gitleaks:allow
  "external-integrations.mycase.com",
  "external.api.recraft.ai", // gitleaks:allow
  "eyesapi.applitools.com", // gitleaks:allow
  "fa.oraclecloud.com",
  "felt.com",
  "fhir-open.cerner.com",
  "fhir.epic.com",
  "fim.api.us.fleetmatics.com", // gitleaks:allow
  "financialmodelingprep.com",
  "finnhub.io",
  "firefly-api.adobe.io", // gitleaks:allow
  "firestore.googleapis.com", // gitleaks:allow
  "firstpromoter.com",
  "fleet-api.prd.na.vn.cloud.tesla.com", // gitleaks:allow
  "forms.googleapis.com", // gitleaks:allow
  "g.codefresh.io",
  "gate.spinnaker.io",
  "gateway.dataminr.com",
  "gateway.prod.bill.com",
  "gateway.remote.com",
  "gateway.storjshare.io",
  "gcp-us-east1.api.carto.com", // gitleaks:allow
  "gds.eligibleapi.com", // gitleaks:allow
  "generativelanguage.googleapis.com", // gitleaks:allow
  "gerrit-review.googlesource.com",
  "global-api.afterpay.com", // gitleaks:allow
  "global.ketchcdn.com",
  "global.thenile.dev",
  "go.urbanairship.com",
  "googleads.googleapis.com", // gitleaks:allow
  "gql.hashnode.com",
  "gql.waveapps.com",
  "graph.facebook.com",
  "graph.threads.net",
  "gw.cmtelecom.com",
  "healthcare.us.stedi.com",
  "heapanalytics.com",
  "hist.databento.com",
  "hosted.mender.io",
  "hq1.appsflyer.com",
  "hub.docker.com",
  "iaas.api.eu01.stackit.cloud", // gitleaks:allow
  "iaas.us-ashburn-1.oraclecloud.com",
  "ica.illumina.com",
  "image-api.photoroom.com", // gitleaks:allow
  "industrial.api.ubidots.com", // gitleaks:allow
  "inject.socketlabs.com",
  "integrate.api.nvidia.com", // gitleaks:allow
  "integrations.expensify.com",
  "inventory.dearsystems.com",
  "io.catchpoint.com",
  "ivs.idenfy.com",
  "judge.me",
  "kibbles.klausapp.com",
  "lambda.us-east-1.amazonaws.com",
  "live-mt-server.wati.io",
  "live.dynatrace.com",
  "loanpro.simnang.com",
  "logs-prod.grafana.net",
  "lr.adobe.io",
  "lsapi.seomoz.com", // gitleaks:allow
  "manage.kontent.ai",
  "management.azure.com",
  "management.hygraph.com",
  "marketplace.walmartapis.com", // gitleaks:allow
  "mastodon.social",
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
  "mcp.sleeknote.com",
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
  "messaging.bandwidth.com",
  "mimir.grafana.net",
  "mingle-ionapi.inforcloudsuite.com", // gitleaks:allow
  "monitoring.us-east-1.amazonaws.com",
  "my.cloudtalk.io",
  "my.dosespot.com",
  "my.geotab.com",
  "my.labguru.com",
  "my.referralcandy.com",
  "my.s4hana.cloud.sap",
  "myapi.logiwa.com", // gitleaks:allow
  "na1.ironcladapp.com",
  "na12.api.project44.com", // gitleaks:allow
  "oauth.reddit.com",
  "ohdear.app",
  "oms.locus-api.com", // gitleaks:allow
  "oneroster-api.classlink.com", // gitleaks:allow
  "onfleet.com",
  "onlinetools.ups.com",
  "open-api.guesty.com", // gitleaks:allow
  "open.parcelpanel.com",
  "open.shopline.com",
  "open.tiktokapis.com", // gitleaks:allow
  "openam.forgerock.com",
  "openapi.ariba.com", // gitleaks:allow
  "openapi.doordash.com", // gitleaks:allow
  "openapi.etsy.com", // gitleaks:allow
  "openapi.tuyaus.com", // gitleaks:allow
  "otx.alienvault.com",
  "packagecloud.io",
  "panel.sendcloud.sc",
  "papertrailapp.com",
  "partners.api.skyscanner.net", // gitleaks:allow
  "payments.braintree-api.com", // gitleaks:allow
  "people.googleapis.com", // gitleaks:allow
  "people.zoho.com",
  "percy.io",
  "person.clearbit.com",
  "pi.pardot.com",
  "pigment.app",
  "pim.plytix.com",
  "platform.cloud.coveo.com",
  "platform.quip.com",
  "platform.ringcentral.com",
  "platform.rise.ai",
  "plausible.io",
  "plus.dnb.com",
  "portal-api.platform.quix.io", // gitleaks:allow
  "portal.biganimal.com",
  "portal.bynder.com",
  "prod.vizionapi.com", // gitleaks:allow
  "production.plaid.com",
  "production.rutterapi.com", // gitleaks:allow
  "ps.pndsn.com",
  "pub.orcid.org",
  "public-api.drata.com", // gitleaks:allow
  "public-api.dronedeploy.com", // gitleaks:allow
  "public-api.easyship.com", // gitleaks:allow
  "public-api.process.st", // gitleaks:allow
  "public-api.shiphero.com", // gitleaks:allow
  "public-api.spendesk.com", // gitleaks:allow
  "public-api.stonly.com", // gitleaks:allow
  "public.api.hospitable.com", // gitleaks:allow
  "public.missiveapp.com",
  "pubsub.googleapis.com", // gitleaks:allow
  "push.databox.com",
  "qualysapi.qualys.com", // gitleaks:allow
  "quay.io",
  "quickbooks.api.intuit.com", // gitleaks:allow
  "r1-api.dotdigital.com", // gitleaks:allow
  "rds.us-east-1.amazonaws.com",
  "readwise.io",
  "rebuyengine.com",
  "redis.googleapis.com", // gitleaks:allow
  "reporting.api.kochava.com", // gitleaks:allow
  "rest.ably.io",
  "rest.avatax.com",
  "rest.clicksend.com",
  "rest.iad-01.braze.com",
  "rest.myabsorb.com",
  "rest.ripplingapis.com", // gitleaks:allow
  "rest.textmagic.com",
  "rest.zuora.com",
  "restapi.ordergroove.com", // gitleaks:allow
  "route53.amazonaws.com",
  "router.hereapi.com", // gitleaks:allow
  "run.googleapis.com", // gitleaks:allow
  "s3.us-east-1.amazonaws.com",
  "s3.wasabisys.com",
  "scribe.6sense.com",
  "search.patentsview.org",
  "secure-wms.com",
  "secure.aha.io",
  "secure.fleetio.com",
  "secure.holistics.io",
  "secure.nmi.com",
  "secure.p01.eloqua.com",
  "secure.payu.com",
  "secure.sysdig.com",
  "securegw.paytm.in",
  "send.api.mailtrap.io", // gitleaks:allow
  "server.smartlead.ai",
  "service5.ultipro.com",
  "services.adroll.com",
  "services.marinetraffic.com",
  "services.sentinel-hub.com",
  "shelly-api-eu.shelly.cloud", // gitleaks:allow
  "shipping-api.pitneybowes.com", // gitleaks:allow
  "sign.zoho.com",
  "signrequest.com",
  "site-api.datocms.com", // gitleaks:allow
  "sms.8x8.com",
  "sns.us-east-1.amazonaws.com",
  "spanner.googleapis.com", // gitleaks:allow
  "sqladmin.googleapis.com", // gitleaks:allow
  "sqs.us-east-1.amazonaws.com",
  "ssapi.shipstation.com", // gitleaks:allow
  "stamped.io",
  "start.exactonline.nl",
  "stock.adobe.io",
  "stoplight.io",
  "storage.googleapis.com", // gitleaks:allow
  "studio.edgeimpulse.com",
  "substack.com",
  "suitetalk.api.netsuite.com", // gitleaks:allow
  "tap-api-v2.proofpoint.com", // gitleaks:allow
  "tempo-prod.grafana.net",
  "terminus.pantheon.io",
  "thingsboard.cloud",
  "thirdparty.qonto.com",
  "unification.useinsider.com",
  "unify.apideck.com", // gitleaks:allow
  "us-east-1-1.aws.cloud2.influxdata.com",
  "us-south.iaas.cloud.ibm.com",
  "us.api.insight.rapid7.com", // gitleaks:allow
  "us.api.knowbe4.com", // gitleaks:allow
  "us.api.konghq.com", // gitleaks:allow
  "us.hevodata.com",
  "us.sms.api.sinch.com", // gitleaks:allow
  "us1.vena.io",
  "us2.api.concursolutions.com", // gitleaks:allow
  "us4-api.outplayhq.com", // gitleaks:allow
  "usea1.sentinelone.net",
  "v3.recurly.com",
  "vault.veevavault.com",
  "waba-v2.360dialog.io",
  "wbsapi.withings.net", // gitleaks:allow
  "wh.riskified.com",
  "withpersona.com",
  "ws-api.toasttab.com", // gitleaks:allow
  "ws-use.brightpearl.com",
  "ws.bluesnap.com",
  "ws.narvar.com",
  "www.alphavantage.co",
  "www.arcgis.com",
  "www.buzzsprout.com",
  "www.cognitoforms.com",
  "www.courtlistener.com",
  "www.debugbear.com",
  "www.dolthub.com",
  "www.doximity.com",
  "www.faire.com",
  "www.formstack.com",
  "www.hackerrank.com",
  "www.meistertask.com",
  "www.signwell.com",
  "www.site24x7.com",
  "www.us-api.morningstar.com", // gitleaks:allow
  "www.workato.com",
  "www.zohoapis.com", // gitleaks:allow
  "xmclouddeploy-api.sitecorecloud.io", // gitleaks:allow
  "xray.cloud.getxray.app",
  "yul1.qualtrics.com",
  "zeus.useparagon.com",
  "zsapi.zscaler.net", // gitleaks:allow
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
