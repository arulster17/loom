# The monthly AWS budget (docs/phase1-m3-spec.md §5.2 budget, §14, §15 D12): a COST budget
# of var.budget_usd a month, with mail at 50%, 80% and 100% of actual spend and at 100% of
# the forecast, all to var.ops_email. §14 gives the plan's figure: $108 a month with the
# c8g.large box (it was $75 with the t4g.medium box), and terraform.tfvars.example carries
# it. The live value is in the gitignored terraform.tfvars, which no test can read.
#
# Addresses this file expects (the spec names none):
#   aws_budgets_budget.monthly                  the budget

mock_provider "aws" {
  source          = "./tests/mocks/aws"
  override_during = plan
}

mock_provider "aws" {
  alias           = "us_east_1"
  source          = "./tests/mocks/aws_us_east_1"
  override_during = plan
}

variables {
  domain          = "example.test"
  brand_name      = "Example Brand"
  ops_email       = "ops@example.test"
  budget_usd      = 108
  releases_bucket = "loom-test-releases"
}

# This run sets budget_usd to 51, a value no file names, so a budget.tf with the amount
# written in (for example limit_amount = "108") fails here. The plan's figure, 108, is
# checked in terraform.tfvars.example by the last run.
run "budget_amount_follows_the_variable" {
  command = plan

  variables {
    budget_usd = 51
  }

  assert {
    condition = (
      aws_budgets_budget.monthly.budget_type == "COST"
      && aws_budgets_budget.monthly.time_unit == "MONTHLY"
      && aws_budgets_budget.monthly.limit_unit == "USD"
      && aws_budgets_budget.monthly.limit_amount == "51"
    )
    error_message = "The budget is a monthly COST budget of var.budget_usd USD (here 51); got ${aws_budgets_budget.monthly.budget_type}, ${aws_budgets_budget.monthly.time_unit}, ${aws_budgets_budget.monthly.limit_amount} ${aws_budgets_budget.monthly.limit_unit}."
  }
}

run "budget_mail_at_50_80_100_actual_and_100_forecast" {
  command = plan

  assert {
    condition     = length(aws_budgets_budget.monthly.notification) == 4
    error_message = "The budget has four notifications (§15 D12); got ${length(aws_budgets_budget.monthly.notification)}."
  }

  assert {
    condition = length(distinct([
      for n in aws_budgets_budget.monthly.notification :
      "${n.notification_type} ${n.comparison_operator} ${n.threshold} ${n.threshold_type}"
    ])) == 4
    error_message = "The four budget notifications must differ in type or threshold; got ${jsonencode([for n in aws_budgets_budget.monthly.notification : [n.notification_type, n.threshold]])}."
  }

  assert {
    condition = alltrue([
      for n in aws_budgets_budget.monthly.notification :
      contains([
        "ACTUAL GREATER_THAN 50 PERCENTAGE",
        "ACTUAL GREATER_THAN 80 PERCENTAGE",
        "ACTUAL GREATER_THAN 100 PERCENTAGE",
        "FORECASTED GREATER_THAN 100 PERCENTAGE",
      ], "${n.notification_type} ${n.comparison_operator} ${n.threshold} ${n.threshold_type}")
    ])
    error_message = "The budget mails at 50%, 80% and 100% of actual spend and at 100% of the forecast (§15 D12); got ${jsonencode([for n in aws_budgets_budget.monthly.notification : [n.notification_type, n.comparison_operator, n.threshold, n.threshold_type]])}."
  }

  assert {
    condition = alltrue([
      for n in aws_budgets_budget.monthly.notification :
      toset(n.subscriber_email_addresses) == toset(["ops@example.test"])
    ])
    error_message = "Every budget notification mails var.ops_email."
  }
}

run "example_tfvars_carries_the_plan_figure" {
  command = plan

  module {
    source = "./tests/fixtures/source_scan"
  }

  assert {
    condition     = output.tfvars_example_budget_usd == ["108"]
    error_message = "terraform.tfvars.example must set budget_usd = 108 once, the plan's figure with the c8g.large box (docs/phase1-m3-spec.md §14); got ${jsonencode(output.tfvars_example_budget_usd)}."
  }
}
