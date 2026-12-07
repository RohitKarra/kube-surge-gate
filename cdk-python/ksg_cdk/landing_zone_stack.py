"""Landing-zone parent stack: wires the nested stacks together.

    LandingZoneStack
    ├── NetworkNestedStack        VPC, subnets, NAT, flow logs
    ├── EksNestedStack            EKS cluster + managed node group
    └── ObservabilityNestedStack  CloudWatch dashboard, alarms, SNS

Nested stacks keep each concern independently updatable and make the
landing zone reusable across environments (dev/staging/prod) by
instantiating this stack once per environment.
"""

import aws_cdk as cdk
from constructs import Construct

from ksg_cdk.eks_stack import EksNestedStack
from ksg_cdk.network_stack import NetworkNestedStack
from ksg_cdk.observability_stack import ObservabilityNestedStack


class LandingZoneStack(cdk.Stack):
    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        cluster_name: str = "surge-gate",
        namespace: str = "surge-gate",
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        network = NetworkNestedStack(self, "Network")
        eks = EksNestedStack(
            self, "Eks", vpc=network.vpc, cluster_name=cluster_name
        )
        ObservabilityNestedStack(
            self,
            "Observability",
            cluster_name=cluster_name,
            namespace=namespace,
        )

        cdk.CfnOutput(self, "VpcId", value=network.vpc.vpc_id)
        cdk.CfnOutput(self, "ClusterName", value=eks.cluster.name or cluster_name)
