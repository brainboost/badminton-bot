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

    template.resource_count_is("AWS::Lambda::Function", 6)
    template.has_resource_properties(
        "AWS::Lambda::Function",
        {
            "Handler": "badminton_bot.handlers.worker",
            "Timeout": 300,
            "Environment": {"Variables": Match.object_like({"HOME": "/tmp"})},
        },
    )
    template.has_resource_properties(
        "AWS::Lambda::Function",
        {
            "Handler": "badminton_bot.handlers.webhook",
            "Environment": {"Variables": Match.object_like({"WORKER_FUNCTION": Match.any_value()})},
        },
    )
    template.has_resource_properties("AWS::Lambda::Url", {"AuthType": "NONE"})
    template.has_output("WebhookUrl", {})
    template.has_resource_properties(
        "AWS::Lambda::Function",
        {"Runtime": "python3.13", "Handler": "badminton_bot.handlers.refresh", "Timeout": 300},
    )
    # A failed run is not retried: the next one is 30 minutes away.
    # Refresh, worker, both weekly poll jobs and the booking polls job: no async retries.
    template.resource_properties_count_is(
        "AWS::Lambda::EventInvokeConfig", {"MaximumRetryAttempts": 0}, 5
    )
    # Booking polls: the close job runs every 20 minutes.
    template.has_resource_properties(
        "AWS::Lambda::Function",
        {"Handler": "badminton_bot.handlers.booking_polls_close", "Timeout": 60},
    )
    template.has_resource_properties(
        "AWS::Scheduler::Schedule", {"ScheduleExpression": "rate(20 minutes)"}
    )
    # Weekly poll: posted Sunday 20:00, stopped Friday 12:00 (Warsaw), template id as input.
    for handler, cron, poll_input in [
        ("poll_post", "cron(0 20 ? * SUN *)", '{"poll":"sat-badminton"}'),
        ("poll_close", "cron(0 12 ? * FRI *)", '{"poll":"sat-badminton"}'),
    ]:
        template.has_resource_properties(
            "AWS::Lambda::Function",
            {"Handler": f"badminton_bot.handlers.{handler}", "Timeout": 60},
        )
        template.has_resource_properties(
            "AWS::Scheduler::Schedule",
            {
                "ScheduleExpression": cron,
                "ScheduleExpressionTimezone": "Europe/Warsaw",
                "Target": Match.object_like({"Input": poll_input}),
            },
        )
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
    template.has_resource(
        "AWS::S3::Bucket", {"DeletionPolicy": "Retain", "UpdateReplacePolicy": "Retain"}
    )
    template.has_resource_properties(
        "AWS::S3::Bucket",
        {"PublicAccessBlockConfiguration": Match.object_like({"BlockPublicAcls": True})},
    )
    template.has_output("KnowledgeBucket", {})
    template.has_resource_properties(
        "AWS::DynamoDB::Table",
        {"TimeToLiveSpecification": {"AttributeName": "expires_at", "Enabled": True}},
    )
    template.has_resource_properties(
        "AWS::Lambda::Function",
        {
            "Handler": "badminton_bot.handlers.worker",
            "Environment": {"Variables": Match.object_like({"TABLE_NAME": Match.any_value()})},
        },
    )
