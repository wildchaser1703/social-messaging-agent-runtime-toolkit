# Run only on the fork. Use the actual modules, local synthetic state and no AWS account.
import json
import os
from pathlib import Path
import re
import subprocess as sp
import tempfile
import uuid
from itertools import product

base = "35874681f2a425693a8670216bd9ff465031216a"
top = Path.cwd()
sandbox = tempfile.TemporaryDirectory()
root = Path(sandbox.name)
env = {k:v for k,v in os.environ.items() if not k.startswith(("AWS_", "TF_"))}
env.update(AWS_ACCESS_KEY_ID="testing", AWS_SECRET_ACCESS_KEY="testing", AWS_EC2_METADATA_DISABLED="true",
           AWS_ENDPOINT_URL="http://127.0.0.1:1", CHECKPOINT_DISABLE="1", TF_IN_AUTOMATION="1")

def tf(*args):
    out = sp.run(["terraform", *args], cwd=root, env=env, text=True, capture_output=True)
    if out.returncode:
        print(out.stdout[-2800:],out.stderr[-2800:])
        out.check_returncode()
    return out.stdout

def modules(old):
    for mod in ("lambdas","monitoring"):
        path = f"infra-terraform/modules/{mod}/main.tf"
        (root/mod).mkdir(exist_ok=True)
        (root/mod/"main.tf").write_bytes(sp.check_output(["git","show",base+":"+path]) if old else Path(path).read_bytes())
    (root/"main.tf").write_text("""
terraform {
  required_providers {
    aws = {
      source = "hashicorp/aws"
      version = ">= 6.37, < 6.69"
    }
  }
}
provider "aws" {
  region = "us-east-1"
  skip_credentials_validation = true
  skip_requesting_account_id = true
  skip_metadata_api_check = true
  skip_region_validation = true
}
variable "scheduler" { type = bool }
variable "buffer" { type = bool }
module "lambdas" {
  source = "./lambdas"
  project_name = "acme"
  environment = "dev"
  enable_scheduler_lambda = var.scheduler
  message_buffering_enabled = var.buffer
  state_table_name = "dev-acme-state"
  memory_id = "acme_memory-abc123"
  layer_arn = "arn:aws:lambda:us-east-1:123456789012:layer:dev-acme-socialagent:1"
  sns_topic_arn = "arn:aws:sns:us-east-1:123456789012:dev-acme-whatsapp"
  recipient_grant_key_arn = "arn:aws:kms:us-east-1:123456789012:key/11111111-2222-3333-4444-555555555555"
  webhook_role_arn = "arn:aws:iam::123456789012:role/dev-acme-lambda-execution"
  notification_role_arn = "arn:aws:iam::123456789012:role/dev-acme-notification-service"
  event_role_arn = "arn:aws:iam::123456789012:role/dev-acme-event-handler"
  webhook_zip_path = "webhook.zip"
  webhook_zip_hash = "webhook-hash"
  notification_zip_path = "notification.zip"
  notification_zip_hash = "notification-hash"
  event_zip_path = "event.zip"
  event_zip_hash = "event-hash"
  scheduler_zip_path = "scheduler.zip"
  scheduler_zip_hash = "scheduler-hash"
}
module "monitoring" {
  source = "./monitoring"
  project_name = "acme"
  environment = "dev"
  runtime_log_group_name = "/aws/example"
  lambda_function_names = []
  lambda_log_group_names = {}
""" + ("" if old else "  dlq_names = module.lambdas.dlq_names\n") + "}\n")

def plan(scheduler,buffer,old):
    queues = ["webhook_dlq","notification_dlq","event_dlq","scheduler_dlq","message_buffer_dlq","message_buffer"]
    targets = ["module.lambdas.aws_sqs_queue."+q for q in queues]
    targets.append("module.monitoring.aws_sns_topic.alarms")
    if not old:
        targets.append("module.monitoring.aws_cloudwatch_metric_alarm.dlq_visible")
    tf("plan","-no-color","-refresh=false","-input=false","-out=plan",
       "-var=scheduler="+str(scheduler).lower(),"-var=buffer="+str(buffer).lower(),
       *["-target="+t for t in targets])
    return json.loads(tf("show","-json","plan"))["resource_changes"]

topic = "arn:aws:sns:us-east-1:123456789012:dev-acme-alarms"
def seed(changes):
    state = {"version":4, "terraform_version":"1.11.4","serial":1,"lineage":str(uuid.uuid4()),"outputs":{},"resources":[]}
    for item in changes:
        if item["type"] not in ("aws_sqs_queue","aws_sns_topic"): continue
        attrs = item["change"]["after"].copy()
        name = attrs["name"]
        attrs.update(tags={},tags_all={})
        if item["type"]=="aws_sqs_queue":
            arn = "arn:aws:sqs:us-east-1:123456789012:"+name
            url = "https://sqs.us-east-1.amazonaws.com/123456789012/"+name
            attrs.update(id=url,url=url,arn=arn)
            if name.endswith("-dlq"):
                assert attrs["message_retention_seconds"]==1209600
            else:
                assert attrs["message_retention_seconds"]==3600
                attrs["redrive_policy"]=json.dumps({"deadLetterTargetArn":arn+"-dlq","maxReceiveCount":5},separators=(",",":"))
        else:
            attrs.update(id=topic,arn=topic)
        instance={"schema_version":0,"attributes":attrs,"sensitive_attributes":[]}
        if "index" in item: instance["index_key"]=item["index"]
        state["resources"].append({"module":item["module_address"],"mode":"managed","type":item["type"],
           "name":item["name"],"provider":'provider["registry.terraform.io/hashicorp/aws"]',"instances":[instance]})
    return state

modules(True)
print(tf("init","-input=false","-no-color"))
print(tf("version"))
cases=list(product([False,True],repeat=2))
states = {args:seed(plan(*args,True)) for args in cases}
modules(False)
for args in cases:
    scheduler,buffer=args
    print(f"Existing queues, scheduler={scheduler}, buffer={buffer}")
    (root/"terraform.tfstate").write_text(json.dumps(states[args]))
    changes=plan(*args,False)
    expected={"dev-acme-"+n+"-dlq" for n in ["webhook","notification","event"]+["scheduler"]*scheduler+["message-buffer"]*buffer}
    updated=set()
    alarms=set()
    for item in changes:
        c=item["change"]
        before,after=c["before"],c["after"]
        print(item["address"],c["actions"])
        assert "delete" not in c["actions"]
        if item["type"]=="aws_sqs_queue":
            assert before["name"]==after["name"] and before["arn"]==after["arn"] and before["id"]==after["id"]
            if item["name"]=="message_buffer":
                assert c["actions"]==["no-op"]
                continue
            assert c["actions"]==["update"]
            assert (before["message_retention_seconds"],after["message_retention_seconds"])==(1209600,86400)
            assert after["sqs_managed_sse_enabled"] is True
            updated.add(after["name"])
        if item["type"]=="aws_cloudwatch_metric_alarm":
            assert c["actions"]==["create"] and after["actions_enabled"]
            assert after["dimensions"]=={"QueueName":item["index"]}
            assert after["alarm_actions"]==[topic],after
            assert after["metric_name"]=="ApproximateNumberOfMessagesVisible"
            assert after["threshold"]==0 and after["comparison_operator"]=="GreaterThanThreshold"
            alarms.add(item["index"])
    assert expected==updated==alarms, (expected,updated,alarms)
    print(f"PASS: {len(updated)} in-place DLQ changes (1209600 -> 86400), {len(alarms)} SNS alarms, zero replacements")
