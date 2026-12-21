// Licensed to the Apache Software Foundation (ASF) under one or more
// contributor license agreements.  See the NOTICE file distributed with
// this work for additional information regarding copyright ownership.
// The ASF licenses this file to You under the Apache License, Version 2.0
// (the "License"); you may not use this file except in compliance with
// the License.  You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

// Lifecycle policies: product owns requirements and tapeouts, fab owns lots,
// steps and tests, customer quality engineers own field failures.
permit(
  principal in Role::"product",
  action == Action::"create-requirement",
  resource
);
permit(
  principal in Role::"product",
  action == Action::"change-requirement",
  resource
) when { resource.status != "CLOSED" };
permit(
  principal in Role::"product",
  action == Action::"create-design-module",
  resource
);
permit(
  principal in Role::"product",
  action == Action::"create-tapeout-version",
  resource
);
permit(
  principal in Role::"product",
  action == Action::"tapeout",
  resource
) when { resource.status == "PLANNED" };
permit(
  principal in Role::"fab",
  action == Action::"start-lot",
  resource
);
permit(
  principal in Role::"fab",
  action == Action::"complete-process-step",
  resource
) when { resource.status != "COMPLETED" };
permit(
  principal in Role::"fab",
  action == Action::"hold-lot",
  resource
) when { resource.status == "RUNNING" };
permit(
  principal in Role::"fab",
  action == Action::"record-wafer-test",
  resource
);
permit(
  principal in Role::"fab",
  action == Action::"retract-wafer-test",
  resource
);
permit(
  principal in Role::"fab",
  action == Action::"reassign-step",
  resource
);
permit(
  principal in Role::"fab",
  action == Action::"raise-yield-alert",
  resource
);
permit(
  principal in Role::"fab",
  action == Action::"record-root-cause",
  resource
);
permit(
  principal in Role::"cqe",
  action == Action::"open-field-failure",
  resource
);
permit(
  principal in Role::"cqe",
  action == Action::"raise-surge-alert",
  resource
);
permit(
  principal in Role::"cqe",
  action == Action::"record-failure-root-cause",
  resource
);
