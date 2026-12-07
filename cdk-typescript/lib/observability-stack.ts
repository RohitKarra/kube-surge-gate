import * as cdk from "aws-cdk-lib";
import * as cloudwatch from "aws-cdk-lib/aws-cloudwatch";
import * as cwActions from "aws-cdk-lib/aws-cloudwatch-actions";
import * as sns from "aws-cdk-lib/aws-sns";
import { Construct } from "constructs";

export interface ObservabilityNestedStackProps extends cdk.NestedStackProps {
  readonly clusterName: string;
}

/**
 * Observability nested stack: CloudWatch dashboard, alarms and SNS.
 * Pre-configures the signals the surge gate depends on: queue depth
 * (the predictive scaling signal), 5xx rate and p95 latency.
 */
export class ObservabilityNestedStack extends cdk.NestedStack {
  public readonly alertTopic: sns.Topic;
  public readonly dashboard: cloudwatch.Dashboard;

  constructor(
    scope: Construct,
    id: string,
    props: ObservabilityNestedStackProps,
  ) {
    super(scope, id, props);

    this.alertTopic = new sns.Topic(this, "SurgeAlerts", {
      displayName: "kube-surge-gate alerts",
    });

    const queueDepth = new cloudwatch.Metric({
      namespace: "SurgeGate",
      metricName: "QueueDepth",
      dimensionsMap: { Service: "surge-service" },
      statistic: "Maximum",
      period: cdk.Duration.seconds(60),
    });
    const errorRate = new cloudwatch.Metric({
      namespace: "SurgeGate",
      metricName: "Http5xxRate",
      dimensionsMap: { Service: "surge-service" },
      statistic: "Average",
      period: cdk.Duration.seconds(60),
    });
    const p95Latency = new cloudwatch.Metric({
      namespace: "SurgeGate",
      metricName: "HttpP95LatencyMs",
      dimensionsMap: { Service: "surge-service" },
      statistic: "Average",
      period: cdk.Duration.seconds(60),
    });

    new cloudwatch.Alarm(this, "QueueDepthCritical", {
      metric: queueDepth,
      threshold: 500,
      evaluationPeriods: 1,
      comparisonOperator:
        cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
      alarmDescription:
        "Checkout queue depth above 500: predictive scaling should " +
        "already be engaged; page if it stays here.",
    }).addAlarmAction(new cwActions.SnsAction(this.alertTopic));

    new cloudwatch.Alarm(this, "High5xxRate", {
      metric: errorRate,
      threshold: 1.0,
      evaluationPeriods: 2,
      comparisonOperator:
        cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
      alarmDescription: "5xx rate above 1% for 2 minutes — surge gate failing.",
    }).addAlarmAction(new cwActions.SnsAction(this.alertTopic));

    new cloudwatch.Alarm(this, "HighP95Latency", {
      metric: p95Latency,
      threshold: 500,
      evaluationPeriods: 2,
      comparisonOperator:
        cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
      alarmDescription: "p95 latency above 500 ms for 2 minutes.",
    }).addAlarmAction(new cwActions.SnsAction(this.alertTopic));

    this.dashboard = new cloudwatch.Dashboard(this, "SurgeDashboard", {
      dashboardName: `${props.clusterName}-surge-gate`,
      widgets: [
        [
          new cloudwatch.GraphWidget({
            title: "Queue depth (predictive signal)",
            left: [queueDepth],
          }),
          new cloudwatch.GraphWidget({
            title: "5xx rate % / p95 latency ms",
            left: [errorRate, p95Latency],
          }),
        ],
      ],
    });

    new cdk.CfnOutput(this, "AlertTopicArn", {
      value: this.alertTopic.topicArn,
    });
    new cdk.CfnOutput(this, "DashboardName", {
      value: this.dashboard.dashboardName,
    });
  }
}
