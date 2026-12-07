"""Observability nested stack: CloudWatch dashboard, alarms and SNS.

Pre-configures the signals the surge gate depends on:
  * API 5xx rate and p95 latency alarms (the symptoms of a surge)
  * a custom-metric alarm on the surge-service queue depth — the
    predictive scaling signal KEDA consumes (see k8s/keda-scaledobject.yaml)
  * a CloudWatch dashboard tying VPC, EKS and application metrics together

All alarms notify one SNS topic so the on-call routing is a single place.
"""

import aws_cdk as cdk
import aws_cdk.aws_cloudwatch as cloudwatch
import aws_cdk.aws_cloudwatch_actions as cw_actions
import aws_cdk.aws_sns as sns
from constructs import Construct


class ObservabilityNestedStack(cdk.NestedStack):
    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        cluster_name: str,
        namespace: str = "surge-gate",
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        self.alert_topic = sns.Topic(
            self,
            "SurgeAlerts",
            display_name="kube-surge-gate alerts",
        )

        # Custom metric emitted by surge-service /metrics and by the
        # Prometheus Adapter (namespace SurgeGate, metric QueueDepth).
        queue_depth = cloudwatch.Metric(
            namespace="SurgeGate",
            metric_name="QueueDepth",
            dimensions_map={"Service": "surge-service"},
            statistic="Maximum",
            period=cdk.Duration.seconds(60),
        )
        error_rate = cloudwatch.Metric(
            namespace="SurgeGate",
            metric_name="Http5xxRate",
            dimensions_map={"Service": "surge-service"},
            statistic="Average",
            period=cdk.Duration.seconds(60),
        )
        p95_latency = cloudwatch.Metric(
            namespace="SurgeGate",
            metric_name="HttpP95LatencyMs",
            dimensions_map={"Service": "surge-service"},
            statistic="Average",
            period=cdk.Duration.seconds(60),
        )

        cloudwatch.Alarm(
            self,
            "QueueDepthCritical",
            metric=queue_depth,
            threshold=500,
            evaluation_periods=1,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
            alarm_description=(
                "Checkout queue depth above 500: predictive scaling should "
                "already be engaged; page if it stays here."
            ),
        ).add_alarm_action(
            cw_actions.SnsAction(self.alert_topic)
        )

        cloudwatch.Alarm(
            self,
            "High5xxRate",
            metric=error_rate,
            threshold=1.0,
            evaluation_periods=2,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
            alarm_description="5xx rate above 1% for 2 minutes — surge gate failing.",
        ).add_alarm_action(cw_actions.SnsAction(self.alert_topic))

        cloudwatch.Alarm(
            self,
            "HighP95Latency",
            metric=p95_latency,
            threshold=500,
            evaluation_periods=2,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
            alarm_description="p95 latency above 500 ms for 2 minutes.",
        ).add_alarm_action(cw_actions.SnsAction(self.alert_topic))

        self.dashboard = cloudwatch.Dashboard(
            self,
            "SurgeDashboard",
            dashboard_name=f"{cluster_name}-surge-gate",
            widgets=[
                [
                    cloudwatch.GraphWidget(
                        title="Queue depth (predictive signal)",
                        left=[queue_depth],
                    ),
                    cloudwatch.GraphWidget(
                        title="5xx rate % / p95 latency ms",
                        left=[error_rate, p95_latency],
                    ),
                ],
            ],
        )

        cdk.CfnOutput(self, "AlertTopicArn", value=self.alert_topic.topic_arn)
        cdk.CfnOutput(self, "DashboardName", value=self.dashboard.dashboard_name)
