# /// script
# requires-python = ">=3.11,<3.12"
# dependencies = ["diagrams==0.25.1"]
# ///
"""Render the AWS architecture figures checked into the backend READMEs."""

from argparse import ArgumentParser
from html import escape
from pathlib import Path

import diagrams
from diagrams import Cluster, Diagram, Edge, Node
from diagrams.aws.compute import EC2, Lambda
from diagrams.aws.database import Aurora
from diagrams.aws.general import Client, InternetAlt1
from diagrams.aws.integration import EventbridgeScheduler, SQS
from diagrams.aws.management import Cloudformation, Cloudwatch, SystemsManager
from diagrams.aws.ml import Bedrock
from diagrams.aws.network import ALB, Privatelink, VPC
from diagrams.aws.security import IAMAWSSts, IAMRole, Shield, WAF
from diagrams.aws.storage import S3
from diagrams.onprem.vcs import Github


GRAPH = {
    "bgcolor": "#ffffff",
    "fontcolor": "#162b40",
    "fontname": "DejaVu Sans",
    "fontsize": "20",
    "labelloc": "t",
    "dpi": "144",
    "nodesep": "0.48",
    "ranksep": "0.76",
    "pad": "0.30",
    "splines": "spline",
}
NODE = {
    "fontcolor": "#162b40",
    "fontname": "DejaVu Sans",
    "fontsize": "12",
}
CONNECTION = {
    "color": "#486581",
    "fontcolor": "#334e68",
    "fontname": "DejaVu Sans",
    "fontsize": "11",
    "arrowsize": "0.74",
    "penwidth": "1.6",
}
NETWORK = {"bgcolor": "#f3f7fc", "color": "#849fba", "fontcolor": "#284767"}
ZONE = {"bgcolor": "#e9f0f8", "color": "#a2b9cf", "fontcolor": "#284767"}
CATALOG = "#8b56aa"
TELEMETRY = "#287561"
RANKING = "#11677a"


class AmazonLocationService(Node):
    # Official AWS Architecture Icons package, July 2026.
    _icon_dir = str(Path(__file__).resolve().parent / "icons")
    _icon = "amazon-location-service.png"


def figure(output, filename, title):
    return Diagram(
        title,
        filename=str(output / filename),
        show=False,
        outformat="png",
        graph_attr=GRAPH,
        node_attr=NODE,
        edge_attr=CONNECTION,
    )


def icon(kind, label, *, nodeid, **attrs):
    # Give the icon and its caption separate rows in the Graphviz node.
    package = Path(diagrams.__file__).resolve().parent.parent
    path = escape(str(package / kind._icon_dir / kind._icon), quote=True)
    lines = "<BR/>".join(map(escape, label.splitlines()))
    cell = (
        '<TABLE BORDER="0" CELLBORDER="0" CELLSPACING="0" CELLPADDING="0">'
        '<TR><TD WIDTH="48" HEIGHT="48" FIXEDSIZE="TRUE">'
        f'<IMG SRC="{path}" SCALE="TRUE"/></TD></TR></TABLE>'
    )
    table = (
        '<<TABLE BORDER="0" CELLBORDER="0" CELLSPACING="0" CELLPADDING="2">'
        f'<TR><TD ALIGN="CENTER">{cell}</TD></TR>'
        f'<TR><TD ALIGN="CENTER">{lines}</TD></TR></TABLE>>'
    )
    return kind(
        table, nodeid=nodeid, shape="plain", fixedsize="false", image="", **attrs
    )


def flow(
    source, target, label="", *, both=False, color="#486581", style="solid", **attrs
):
    source.connect(
        target,
        Edge(
            forward=True, reverse=both, label=label, color=color, style=style, **attrs
        ),
    )


def protection(control, edge, label):
    flow(control, edge, label, style="dotted", color="#9b4958", arrowhead="none")


def service(output):
    with figure(output, "aws-service-data", "Tokyo API | Service and data plane"):
        client = icon(
            Client, "iOS URLSession\nCLI curl", nodeid="client", group="request"
        )
        sources = icon(
            InternetAlt1,
            "Open-Meteo JMA MSM\nNOAA Himawari\nHugging Face history",
            nodeid="sources",
        )
        shield = icon(Shield, "Shield Standard\nL3/L4 protection", nodeid="shield")
        waf = icon(
            WAF,
            "Regional WAF • per IP / 60 s\nGeneral 100 / 1,200 shared\nAssets 480 / 4,800 shared",
            nodeid="waf",
        )

        with Cluster("Application VPC • Tokyo", graph_attr=NETWORK):
            edge = icon(
                ALB,
                "Internet-facing ALB\nIPv4 allowlist • mTLS Verify",
                nodeid="alb",
                group="request",
            )
            collector = icon(
                EC2,
                "Source collector\nt3.medium • HTTPS egress only",
                nodeid="collector",
            )
            with Cluster("Private subnet", graph_attr=ZONE):
                api = icon(
                    EC2,
                    "API • c7i.large\nLocal EBS and SQLite\nIngress from ALB SG only",
                    nodeid="api",
                    group="request",
                )
                compute = icon(EC2, "UV, shortwave + CFD\nc6a.32xlarge", nodeid="compute")
                baker = icon(EC2, "CPU PRT lighting\nc7i.24xlarge", nodeid="baker")
                sql_endpoint = icon(Privatelink, "DSQL PrivateLink\nTCP 5432", nodeid="sql_endpoint")
                relay_endpoint = icon(Privatelink, "Lambda PrivateLink\nTCP 443", nodeid="relay_endpoint")
            endpoint = icon(VPC, "S3 gateway endpoint", nodeid="gateway")

        with Cluster("Private S3 data", graph_attr=NETWORK):
            ingest = icon(S3, "Ingest\nWeather and static assets", nodeid="ingest")
            frames = icon(S3, "Raster archive\nComplete-slot index", nodeid="frames")
            catalog = icon(
                S3,
                "Private catalog bucket\nMap and snapshot metadata\nPLATEAU asset range packs",
                nodeid="catalog",
            )

        counts = icon(Aurora, "Aurora DSQL\nOpt-in daily counts\n30-day retention", nodeid="dsql")
        catalog_target = icon(
            Lambda,
            "Regional API Lambda\nShared regional concurrency\nMetadata, PLATEAU assets and place search",
            nodeid="lambda",
        )
        places = icon(
            AmazonLocationService,
            "Amazon Location Service\nPlaces V2",
            nodeid="places",
        )
        relay = icon(Lambda, "Landmark ranking relay\nTokyo", nodeid="relay")
        bedrock = icon(Bedrock, "Amazon Bedrock\nClaude Sonnet 4.5 • US profile", nodeid="bedrock")
        logs = icon(Cloudwatch, "CloudWatch\nLambda logs", nodeid="cloudwatch")

        protection(shield, edge, "managed protection")
        protection(waf, edge, "web ACL association")
        flow(
            client,
            edge,
            "HTTPS 443\nrequest and response",
            both=True,
            color="#1e4b76",
            penwidth="2.3",
            weight="20",
        )
        flow(
            edge,
            api,
            "VPC HTTP 8765\nAPI GETs + telemetry POST",
            both=True,
            color="#1e4b76",
            penwidth="2.3",
            weight="20",
        )
        flow(
            edge,
            catalog_target,
            "exact GET rules\nincluding /v1/places/search",
            both=True,
            color=CATALOG,
        )
        flow(
            catalog_target,
            catalog,
            "read catalogs and\nbounded asset ranges",
            color=CATALOG,
        )
        flow(
            catalog_target,
            places,
            "SigV4 Places requests\nand responses",
            both=True,
            color=CATALOG,
        )
        flow(catalog_target, logs, "logs", color=CATALOG)
        flow(sources, collector, "source data\nover collector-initiated HTTPS")
        flow(collector, ingest, "SigV4 inputs")
        flow(compute, endpoint, "read inputs\npublish slots", both=True)
        flow(baker, endpoint, "read inputs\npublish lighting", both=True)
        flow(api, relay_endpoint, "Signed Invoke", both=True, color=RANKING)
        flow(relay_endpoint, relay, "Public OSM landmark fields", both=True, color=RANKING)
        flow(relay, bedrock, "Signed HTTPS • Converse", both=True, color=RANKING)
        flow(api, sql_endpoint, "Async coarse counters", color=TELEMETRY)
        flow(sql_endpoint, counts, "TLS + IAM DB auth", both=True, color=TELEMETRY)
        flow(api, endpoint, "verify and mirror")
        flow(endpoint, ingest)
        flow(endpoint, frames)
        flow(endpoint, catalog, "publish verified data", color=CATALOG)


def deployment(output):
    with figure(output, "aws-deploy-control", "Tokyo API | Deploy and control plane"):
        github = icon(Github, "GitHub Actions\nProtected main branch", nodeid="github")
        sts = icon(IAMAWSSts, "AWS STS / IAM\nScoped temporary sessions", nodeid="sts")
        backend_role = icon(IAMRole, "Backend publisher role", nodeid="backend_role")
        collector_role = icon(
            IAMRole, "Collector publisher role", nodeid="collector_role"
        )
        catalog_role = icon(IAMRole, "Catalog publisher role", nodeid="catalog_role")
        artifacts = icon(
            S3,
            "Private S3 artifacts\nBackend and collector releases",
            nodeid="artifacts",
        )

        with Cluster("Scoped SSM Run Command", graph_attr=NETWORK):
            backend_command = icon(
                SystemsManager,
                "Fixed backend document\nCompute and API only",
                nodeid="backend_ssm",
            )
            collector_command = icon(
                SystemsManager,
                "TokyoCollectorDeploy\nExact collector instance",
                nodeid="collector_ssm",
            )

        with Cluster("Catalog Lambda deployment", graph_attr=NETWORK):
            candidate = icon(
                Lambda,
                "Candidate code\nSmoke-test metadata and assets",
                nodeid="catalog_candidate",
            )
            alias = icon(
                Lambda,
                "Live alias\nPublished version",
                nodeid="catalog_alias",
            )

        with Cluster("EC2 instances in the application VPC", graph_attr=NETWORK):
            backend = icon(
                EC2,
                "Compute + API\nVerify SHA-256\nInstall offline with uv",
                nodeid="backend",
            )
            collector = icon(
                EC2,
                "Source collector\nVerify SHA-256\nRestart source units",
                nodeid="collector",
            )
            baker = icon(
                EC2, "Private bake worker\nVerify promoted release", nodeid="baker"
            )

        pointer = icon(
            S3,
            "Bake release pointer\ndeployment/bake-current.json",
            nodeid="bake_pointer",
        )
        scheduler = icon(
            EventbridgeScheduler,
            "EventBridge Scheduler\n13:03 JST daily",
            nodeid="scheduler",
        )

        with Cluster("Operator-managed infrastructure", graph_attr=NETWORK):
            cloudformation = icon(Cloudformation, "CloudFormation\nReviewed templates", nodeid="infra")
            encoder = icon(Lambda, "Private texture encoder\nPinned artifact + SQS cap", nodeid="encoder")
            telemetry = icon(Aurora, "Private Aurora DSQL\nALB POST rule toggle", nodeid="telemetry")
        flow(cloudformation, encoder, "apply encoder stack", color=CATALOG)
        flow(cloudformation, telemetry, "apply telemetry stack", color=TELEMETRY)
        flow(github, sts, "OIDC token")
        flow(sts, backend_role)
        flow(sts, collector_role)
        flow(sts, catalog_role, color=CATALOG)
        flow(
            catalog_role,
            candidate,
            "upload ZIP to exact function",
            color=CATALOG,
        )
        flow(
            candidate,
            alias,
            "publish with ZIP SHA-256\nthen move alias",
            color=CATALOG,
        )
        flow(backend_role, artifacts, "upload backend")
        flow(collector_role, artifacts, "upload collector")
        flow(backend_role, backend_command, "release ID\nand SHA-256")
        flow(collector_role, collector_command, "release ID\nand SHA-256")
        flow(backend_command, backend, "SSM Agent", style="dashed")
        flow(collector_command, collector, "SSM Agent", style="dashed")
        flow(backend_role, pointer, "promote after\nboth deploys pass", style="dashed")
        flow(pointer, baker, "read pointer and artifact\non scheduled wake")
        flow(scheduler, baker, "StartInstances\nexact bake instance", style="dashed")


def compute_split(output):
    with figure(
        output, "aws-compute-serving-split", "Tokyo API | Raster compute and serving"
    ):
        client = icon(Client, "iOS / CLI", nodeid="client")
        edge = icon(
            ALB, "Internet-facing ALB\nmTLS and WAF", nodeid="alb", group="request"
        )
        with Cluster("Private subnet • Application VPC", graph_attr=NETWORK):
            api = icon(
                EC2,
                "API and frame mirror\nRead-only archive role",
                nodeid="api",
                group="request",
            )
            compute = icon(
                EC2, "Raster compute\nArchive publisher role", nodeid="compute"
            )
        frames = icon(
            S3, "Private raster archive\nShards first, index last", nodeid="frames"
        )

        flow(
            client,
            edge,
            "HTTPS 443\nrequest and response",
            both=True,
            color="#1e4b76",
            penwidth="2.3",
            weight="20",
        )
        flow(
            edge,
            api,
            "Raster data requests\nVPC HTTP 8765",
            both=True,
            color="#1e4b76",
            penwidth="2.3",
            weight="20",
        )
        flow(compute, frames, "TLS via S3 gateway\npublish complete frames")
        flow(frames, api, "TLS via S3 gateway\nverify and mirror")


def lighting_encoding(output):
    with figure(output, "aws-lighting-encoding", "Tokyo API | Private lighting encoding"):
        with Cluster("Private subnet • Application VPC", graph_attr=NETWORK):
            baker = icon(EC2, "Lighting bake EC2\nTrace light and assemble slots", nodeid="baker")
            gateway = icon(VPC, "S3 gateway endpoint", nodeid="gateway")
        with Cluster("AWS managed encoding", graph_attr=NETWORK):
            spool = icon(S3, "Private S3 spool\nJobs and completed textures", nodeid="spool")
            queue = icon(SQS, "SQS tile queue\nRetries and dead-letter queue", nodeid="queue")
            encoder = icon(
                Lambda, "Texture encoding\n48 concurrent workers\nASTC KTX2 and PNG", nodeid="encoder"
            )
        out = icon(S3, "Private lighting data\nVerified SQLite + manifest\nAtomic current pointer", nodeid="lighting")
        flow(baker, gateway, "Submit jobs and fetch results", both=True)
        flow(gateway, spool, "Private S3 access", both=True)
        flow(spool, queue, "Job-created events", color=CATALOG)
        flow(queue, encoder, "One tile per invocation", color=CATALOG)
        flow(encoder, spool, "Read job and write result", both=True, color=CATALOG, constraint="false")
        flow(gateway, out, "Publish verified slot")


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output-dir", type=Path, default=Path(__file__).resolve().parent
    )
    args = parser.parse_args()
    args.output_dir.mkdir(parents=True, exist_ok=True)
    service(args.output_dir)
    deployment(args.output_dir)
    compute_split(args.output_dir)
    lighting_encoding(args.output_dir)


if __name__ == "__main__":
    main()
