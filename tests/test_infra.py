import aws_cdk as cdk
from aws_cdk.assertions import Match, Template

from infra.stack import LAMBDA_BUILD, BotStack


def test_stack():
    LAMBDA_BUILD.mkdir(parents=True, exist_ok=True)  # real build not needed to synth
    app = cdk.App()
    template = Template.from_stack(
        BotStack(
            app,
            "BadmintonBot",
            alarm_email="ops@example.com",
            env=cdk.Environment(account="111111111111", region="eu-central-1"),
        )
    )

    template.resource_count_is("AWS::Lambda::Function", 1)
    template.has_resource_properties(
        "AWS::Lambda::Function",
        {"Runtime": "python3.13", "Handler": "badminton_bot.handlers.refresh", "Timeout": 300},
    )
    # A failed run is not retried: the next one is 30 minutes away.
    template.has_resource_properties("AWS::Lambda::EventInvokeConfig", {"MaximumRetryAttempts": 0})
    template.has_resource_properties(
        "AWS::Scheduler::Schedule",
        {
            "ScheduleExpression": "cron(0/30 7-22 * * ? *)",
            "ScheduleExpressionTimezone": "Europe/Warsaw",
        },
    )
    template.has_resource_properties(
        "AWS::CloudWatch::Alarm",
        {"MetricName": "Errors", "Threshold": 3, "TreatMissingData": "notBreaching"},
    )
    template.has_resource_properties(
        "AWS::SNS::Subscription", {"Protocol": "email", "Endpoint": "ops@example.com"}
    )
    template.has_resource_properties(
        "AWS::IAM::Policy",
        Match.object_like(
            {
                "PolicyDocument": {
                    "Statement": Match.array_with(
                        [Match.object_like({"Action": "ssm:GetParameters"})]
                    )
                }
            }
        ),
    )
