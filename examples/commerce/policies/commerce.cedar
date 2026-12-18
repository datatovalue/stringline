@id("commerce.orders_agent_read")
permit (
  principal in Acme::Group::"group:default/analytics",
  action == Acme::Action::"query",
  resource == Acme::Dataset::"dataset:commerce/orders"
);

// A column without a personalData label is unassessed, which is not none: it counts as personal here.
@id("global.personal_data_restricted")
forbid (
  principal,
  action == Acme::Action::"query",
  resource is Acme::Column
)
when { resource.personalData != "none" }
unless { principal in Acme::Group::"group:default/privacy" };
