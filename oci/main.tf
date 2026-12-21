// MoQ relay perf lab on OCI: one relay host + N load-generator hosts on a
// private VCN, sized so the load generators cannot become the bottleneck.
//
// On the Linode pair this replaces, the client saturated before the relay did,
// which invalidated every high-end latency number. Here the client fleet is deliberately over-provisioned.
//
// One root module. An environment, envs/<env>.tfvars (shared, tracked) and/or
// envs/<env>.local.tfvars (one tester's own settings, gitignored), says where
// and how big; a deployment is a named instance of one, with its own Terraform
// workspace, and every resource it creates is named and tagged for it. Drive it
// through ./bin/testbed.sh, which keeps a deployment and its environment
// together:
//
//   ./bin/testbed.sh fanout-1 plan --env moqbench-testbed
//   ./bin/testbed.sh fanout-1 up -y
//
// Bare metal BM.Standard.E6.256 (256 cores, 200 Gbps) is the "no excuses"
// option.

terraform {
  required_version = ">= 1.5"
  required_providers {
    oci = {
      source  = "oracle/oci"
      version = "~> 6.0"
    }
  }
}

provider "oci" {
  tenancy_ocid        = var.tenancy_ocid
  region              = var.region
  auth                = var.auth
  config_file_profile = var.config_file_profile
}

// Authentication: a profile in the tester's own ~/.oci/config, named in their
// envs/<env>.local.tfvars (or exported as TF_VAR_*). Keys and session tokens
// stay in ~/.oci; nothing in this repo holds one.
variable "config_file_profile" {
  type    = string
  default = "DEFAULT"
}
variable "auth" {
  type    = string
  default = "APIKey"
  validation {
    condition     = contains(["APIKey", "SecurityToken"], var.auth)
    error_message = "auth must be APIKey or SecurityToken."
  }
}
variable "tenancy_ocid" {
  type        = string
  description = "Tenancy the credentials authenticate against."
}

// Deployment target. Usually the tenancy the credentials belong to;
// target_tenancy_ocid deploys into another one.
variable "target_tenancy_ocid" {
  type    = string
  default = ""
}
variable "expected_tenancy_name" {
  type        = string
  default     = ""
  description = "If set, refuse to plan unless the target tenancy has this name. Catches a wrong profile before it creates anything."
}
variable "compartment_ocid" { type = string }
variable "region" { type = string }
// The environment (envs/<env>.tfvars) this deployment was made from; the
// deployment itself is the Terraform workspace. bin/testbed.sh sets it.
variable "environment" {
  type    = string
  default = ""
}
variable "owner" {
  type        = string
  default     = ""
  description = "Tagged on every resource when set, so shared compartments show whose lab it is."
}

// Who may reach the hosts from outside the VCN: the laptop/VPN egress, plus
// any load generator that is not in this VCN (cross-region runs). Benchmark
// traffic inside the VCN is unrestricted regardless.
variable "allowed_cidrs" {
  type = list(string)
  validation {
    condition     = length(var.allowed_cidrs) > 0 && alltrue([for c in var.allowed_cidrs : can(cidrnetmask(c))])
    error_message = "allowed_cidrs must be a non-empty list of IPv4 CIDRs."
  }
}
// The tester's SSH key: the .pub beside it goes onto every host, and the
// drivers (testbed-provision.sh, relay-load.sh, ...) use the private key via the ssh_key_file
// output, so it is configured in exactly one place.
variable "extra_tcp_ports" {
  description = "More TCP ports to open to allowed_cidrs (contribution cross traffic, say)."
  type        = list(number)
  default     = []
}
variable "extra_udp_ports" {
  description = "More UDP ports to open to allowed_cidrs (SRT 9000, RIST 8192-8194, cross traffic)."
  type        = list(number)
  default     = []
}

// Hosts of the same fabric in other regions, as /32s: they reach the relays'
// client and peering ports over the Internet gateway, and nothing else.
variable "fabric_peers" {
  type    = list(string)
  default = []
  validation {
    condition     = alltrue([for c in var.fabric_peers : can(cidrnetmask(c)) && endswith(c, "/32")])
    error_message = "fabric_peers must be single IPv4 addresses, as /32."
  }
}

variable "ssh_key_file" {
  type        = string
  description = "Path to your SSH private key, e.g. ~/.ssh/id_ed25519; <path>.pub must exist."
}

variable "availability_domain" {
  type        = string
  default     = ""
  description = "Leave empty to use the first AD in the region."
}

// Networking launch type: VFIO (SR-IOV) or PARAVIRTUALIZED. Empty keeps the
// image's default.
variable "network_type" {
  type    = string
  default = ""
  validation {
    condition     = contains(["", "VFIO", "PARAVIRTUALIZED"], var.network_type)
    error_message = "network_type must be VFIO or PARAVIRTUALIZED."
  }
}

// Relay: the system under test. x86 by choice, so the existing x86-64/glibc-2.35
// binaries run unmodified and the comparison isn't confounded by an ISA change.
//
// 1 OCPU = 1 physical core = 2 vCPU on x86, 1 Gbps/OCPU. 48 OCPU matches
// c7gn.12xlarge's 48 *physical* cores (Graviton3E has no SMT, so its 48 vCPU
// are 48 cores — an x86 match needs 48 OCPU, not 24).
//
// Network is 1 Gbps/OCPU (cap 99), so cores buy headroom: 48 OCPU = 48 Gbps,
// 64 = 64, 94 = 94. Size against the relay's expected per-core
// throughput, not against a smaller testbed's ceiling.
variable "relay_shape" {
  type    = string
  default = "VM.Standard.E6.Flex"
}
variable "relay_ocpus" { default = 94 } // 94 Gbps, the VM ceiling
variable "relay_memory_gb" { default = 188 }
// Relays of one shape; more than one for a relay fabric.
variable "relay_count" {
  default = 1
  validation {
    condition     = var.relay_count >= 1
    error_message = "relay_count must be at least 1."
  }
}

// Load generators: several hosts so one client CPU never caps the measurement.
// One load generator, matching the reference 2-host topology: the publisher
// lives on the relay host, so the only measured network path is the
// relay->subscriber fan-out. Sized large enough that the client cannot cap the
// measurement (the 8-core Linode client did, invalidating every
// high-subscriber latency number) — verify per run via client_box_busy_pct.
variable "client_count" { default = 1 } // publisher is co-located on the relay host
variable "client_shape" {
  type    = string
  default = "VM.Standard.E6.Flex"
}
variable "client_ocpus" { default = 32 }
variable "client_memory_gb" { default = 64 }

// Monitor/probe: a small host off the measured path that carries every load
// tool. Effective-capacity runs keep the publisher on the relay host; this is
// for the other tests — publishing from off-box, probing a relay under load,
// watching the fleet — without borrowing cores from the relay or the load
// generators. 0 where an environment does not need one.
variable "probe_count" { default = 0 }
variable "probe_shape" {
  type    = string
  default = "VM.Standard.E5.Flex"
}
variable "probe_ocpus" { default = 4 }
variable "probe_memory_gb" { default = 8 }

// Router: a host between the relays and the clients that carries every impairment, so that no measured
// host pays for it. Each client gets a second VNIC in the far subnet; traffic between that address and
// the relays' subnet passes the router both ways, while the primary addresses stay a direct path.
// Twice the largest measured host by default: a VM's bandwidth covers all its VNICs, and the router's
// carry both directions.
variable "router_count" {
  default = 0
  validation {
    condition     = contains([0, 1], var.router_count)
    error_message = "router_count must be 0 or 1."
  }
}
variable "router_shape" {
  type    = string
  default = "VM.Standard.E6.Flex"
}
variable "router_ocpus" {
  type    = number
  default = null
}
variable "router_memory_gb" {
  type    = number
  default = null
}

// Ubuntu 22.04 to match the existing toolchain (glibc 2.35 binaries), or Oracle
// Linux 9 (glibc 2.34) with os = "oraclelinux".
variable "image_ocid" {
  type        = string
  default     = ""
  description = "Image OCID for your region: Canonical-Ubuntu-22.04, or Oracle-Linux-9 with os = oraclelinux. Empty takes the region's newest Ubuntu 24.04 or Oracle Linux 9."
}

// The image's distribution: its login user and first-boot packages.
variable "os" {
  type    = string
  default = "ubuntu"
  validation {
    condition     = contains(["ubuntu", "oraclelinux"], var.os)
    error_message = "os must be ubuntu or oraclelinux."
  }
}

locals {
  target_tenancy = var.target_tenancy_ocid != "" ? var.target_tenancy_ocid : var.tenancy_ocid
  // Every resource is named and tagged for its deployment, so several can share
  // a compartment and the console shows which one a resource belongs to.
  deployment = terraform.workspace
  tags = merge({ project = "moqbench", deployment = local.deployment },
    var.environment != "" ? { environment = var.environment } : {},
  var.owner != "" ? { owner = var.owner } : {})
  // VCN DNS label: letters and digits only, at most 15.
  dns_label      = substr(replace(lower(local.deployment), "/[^a-z0-9]/", ""), 0, 15)
  ssh_public_key = trimspace(file(pathexpand("${var.ssh_key_file}.pub")))
  ad             = var.availability_domain != "" ? var.availability_domain : data.oci_identity_availability_domains.ads.availability_domains[0].name
  // Ports the harness uses: SSH, MoQ relay range, relay admin, node_exporter, plus the extras.
  ingress_tcp = distinct(concat([22, 4433, 4533, 4500, 9100, 5201], var.extra_tcp_ports))
  ingress_udp = distinct(concat([443, 4433, 4533, 5201], var.extra_udp_ports))
  // MoQT clients and moq-fabric peering.
  fabric_udp   = [4433, 33434]
  router_ocpus = coalesce(var.router_ocpus, min(94, 2 * max(var.relay_ocpus, var.client_ocpus)))
  image        = var.image_ocid != "" ? var.image_ocid : data.oci_core_images.newest[0].images[0].id
}

data "oci_core_images" "newest" {
  count                    = var.image_ocid == "" ? 1 : 0
  compartment_id           = local.target_tenancy
  operating_system         = var.os == "oraclelinux" ? "Oracle Linux" : "Canonical Ubuntu"
  operating_system_version = var.os == "oraclelinux" ? "9" : "24.04"
  shape                    = var.relay_shape
  sort_by                  = "TIMECREATED"
  sort_order               = "DESC"
}

data "oci_identity_availability_domains" "ads" {
  compartment_id = local.target_tenancy
}

data "oci_identity_tenancy" "target" {
  tenancy_id = local.target_tenancy
}

// Nothing is created until the target checks out. With expected_tenancy_name
// set, the security list is never opened to the Internet: the operator's /32 is
// all the access a run needs.
resource "terraform_data" "target_guard" {
  input = { tenancy = local.target_tenancy, compartment = var.compartment_ocid, region = var.region }
  lifecycle {
    precondition {
      condition     = var.expected_tenancy_name == "" || data.oci_identity_tenancy.target.name == var.expected_tenancy_name
      error_message = "Target tenancy is not ${var.expected_tenancy_name}. Check config_file_profile and target_tenancy_ocid for this environment."
    }
    precondition {
      condition     = var.expected_tenancy_name == "" || !contains([for c in var.allowed_cidrs : split("/", c)[1]], "0")
      error_message = "allowed_cidrs may not contain a /0 when expected_tenancy_name is set."
    }
  }
}

resource "oci_core_vcn" "lab" {
  compartment_id = var.compartment_ocid
  cidr_blocks    = ["10.42.0.0/16"]
  display_name   = "${local.deployment}-vcn"
  dns_label      = local.dns_label
  freeform_tags  = local.tags
  depends_on     = [terraform_data.target_guard]
}

resource "oci_core_internet_gateway" "gw" {
  compartment_id = var.compartment_ocid
  vcn_id         = oci_core_vcn.lab.id
  display_name   = "${local.deployment}-igw"
}

resource "oci_core_route_table" "rt" {
  compartment_id = var.compartment_ocid
  vcn_id         = oci_core_vcn.lab.id
  display_name   = "${local.deployment}-rt"
  route_rules {
    destination       = "0.0.0.0/0"
    network_entity_id = oci_core_internet_gateway.gw.id
  }
  dynamic "route_rules" {
    for_each = data.oci_core_private_ips.router_near[*].private_ips[0].id
    content {
      destination       = local.far_cidr
      network_entity_id = route_rules.value
    }
  }
}

resource "oci_core_security_list" "sl" {
  compartment_id = var.compartment_ocid
  vcn_id         = oci_core_vcn.lab.id
  display_name   = "${local.deployment}-sl"

  egress_security_rules {
    destination = "0.0.0.0/0"
    protocol    = "all"
  }

  // Unrestricted inside the VCN: this is where the benchmark traffic lives, and
  // per-port rules would only add a variable we do not want to measure.
  // Stateless in both directions: a full connection-tracking table drops packets.
  egress_security_rules {
    destination = "10.42.0.0/16"
    protocol    = "all"
    stateless   = true
  }
  ingress_security_rules {
    source    = "10.42.0.0/16"
    protocol  = "all"
    stateless = true
  }

  dynamic "ingress_security_rules" {
    for_each = setproduct(var.allowed_cidrs, local.ingress_tcp)
    content {
      source   = ingress_security_rules.value[0]
      protocol = "6" // TCP
      tcp_options {
        min = ingress_security_rules.value[1]
        max = ingress_security_rules.value[1]
      }
    }
  }

  dynamic "ingress_security_rules" {
    for_each = setproduct(var.allowed_cidrs, local.ingress_udp)
    content {
      source   = ingress_security_rules.value[0]
      protocol = "17" // UDP
      udp_options {
        min = ingress_security_rules.value[1]
        max = ingress_security_rules.value[1]
      }
    }
  }

  dynamic "ingress_security_rules" {
    for_each = setproduct(var.fabric_peers, local.fabric_udp)
    content {
      source   = ingress_security_rules.value[0]
      protocol = "17" // UDP
      udp_options {
        min = ingress_security_rules.value[1]
        max = ingress_security_rules.value[1]
      }
    }
  }

  ingress_security_rules {
    source   = "0.0.0.0/0"
    protocol = "1" // ICMP
    icmp_options {
      type = 3
      code = 4
    }
  }

  dynamic "ingress_security_rules" {
    for_each = concat(var.allowed_cidrs, var.fabric_peers)
    content {
      source   = ingress_security_rules.value
      protocol = "1" // ICMP echo, for RTT checks
      icmp_options {
        type = 8
      }
    }
  }
}

resource "oci_core_subnet" "lab" {
  compartment_id    = var.compartment_ocid
  vcn_id            = oci_core_vcn.lab.id
  cidr_block        = local.lab_cidr
  display_name      = "${local.deployment}-subnet"
  dns_label         = "lab"
  route_table_id    = oci_core_route_table.rt.id
  security_list_ids = [oci_core_security_list.sl.id]
}

// Kernel + limits tuning applied at first boot, identical on every host, so the
// relay and the load generators are never tuned differently by accident.
locals {
  cloud_init = base64encode(templatefile("${path.module}/cloud-init.yaml.tftpl", { os = var.os }))
}

moved {
  from = oci_core_instance.relay
  to   = oci_core_instance.relay[0]
}

resource "oci_core_instance" "relay" {
  count               = var.relay_count
  compartment_id      = var.compartment_ocid
  availability_domain = local.ad
  display_name        = "${local.deployment}-relay-${format("%02d", count.index + 1)}"
  shape               = var.relay_shape
  freeform_tags       = local.tags

  // Keep legacy IMDSv1 endpoints disabled; this workload does not need them.
  // This also supports environments whose policies require secure metadata access.
  instance_options {
    are_legacy_imds_endpoints_disabled = true
  }

  dynamic "launch_options" {
    for_each = var.network_type != "" ? [var.network_type] : []
    content {
      network_type = launch_options.value
    }
  }

  shape_config {
    ocpus         = var.relay_ocpus
    memory_in_gbs = var.relay_memory_gb
  }

  create_vnic_details {
    subnet_id        = oci_core_subnet.lab.id
    assign_public_ip = true
    hostname_label   = "moq-relay-${format("%02d", count.index + 1)}"
  }

  source_details {
    source_type             = "image"
    source_id               = local.image
    boot_volume_size_in_gbs = 100
  }

  metadata = {
    ssh_authorized_keys = local.ssh_public_key
    user_data           = local.cloud_init
  }
}

resource "oci_core_instance" "client" {
  count               = var.client_count
  compartment_id      = var.compartment_ocid
  availability_domain = local.ad
  display_name        = "${local.deployment}-client-${format("%02d", count.index + 1)}"
  shape               = var.client_shape
  freeform_tags       = local.tags

  // Keep legacy IMDSv1 endpoints disabled; this workload does not need them.
  // This also supports environments whose policies require secure metadata access.
  instance_options {
    are_legacy_imds_endpoints_disabled = true
  }

  dynamic "launch_options" {
    for_each = var.network_type != "" ? [var.network_type] : []
    content {
      network_type = launch_options.value
    }
  }

  shape_config {
    ocpus         = var.client_ocpus
    memory_in_gbs = var.client_memory_gb
  }

  create_vnic_details {
    subnet_id        = oci_core_subnet.lab.id
    assign_public_ip = true
    hostname_label   = "moq-client-${format("%02d", count.index + 1)}"
  }

  source_details {
    source_type             = "image"
    source_id               = local.image
    boot_volume_size_in_gbs = 60
  }

  metadata = {
    ssh_authorized_keys = local.ssh_public_key
    user_data           = local.cloud_init
  }
}

resource "oci_core_instance" "probe" {
  count               = var.probe_count
  compartment_id      = var.compartment_ocid
  availability_domain = local.ad
  display_name        = "${local.deployment}-probe-${format("%02d", count.index + 1)}"
  shape               = var.probe_shape
  freeform_tags       = local.tags

  instance_options {
    are_legacy_imds_endpoints_disabled = true
  }

  dynamic "launch_options" {
    for_each = var.network_type != "" ? [var.network_type] : []
    content {
      network_type = launch_options.value
    }
  }

  shape_config {
    ocpus         = var.probe_ocpus
    memory_in_gbs = var.probe_memory_gb
  }

  create_vnic_details {
    subnet_id        = oci_core_subnet.lab.id
    assign_public_ip = true
    hostname_label   = "moq-probe-${format("%02d", count.index + 1)}"
  }

  source_details {
    source_type             = "image"
    source_id               = local.image
    boot_volume_size_in_gbs = 60
  }

  metadata = {
    ssh_authorized_keys = local.ssh_public_key
    user_data           = local.cloud_init
  }
}

// The router's own subnet holds its near leg: the lab subnet's route table names that leg, so it cannot
// sit in the lab subnet itself.
locals {
  lab_cidr  = "10.42.1.0/24"
  far_cidr  = "10.42.2.0/24"
  near_cidr = "10.42.3.0/24"
}

resource "oci_core_route_table" "near" {
  count          = var.router_count
  compartment_id = var.compartment_ocid
  vcn_id         = oci_core_vcn.lab.id
  display_name   = "${local.deployment}-rt-near"
  route_rules {
    destination       = "0.0.0.0/0"
    network_entity_id = oci_core_internet_gateway.gw.id
  }
}

resource "oci_core_subnet" "near" {
  count             = var.router_count
  compartment_id    = var.compartment_ocid
  vcn_id            = oci_core_vcn.lab.id
  cidr_block        = local.near_cidr
  display_name      = "${local.deployment}-subnet-near"
  route_table_id    = oci_core_route_table.near[0].id
  security_list_ids = [oci_core_security_list.sl.id]
}

resource "oci_core_subnet" "far" {
  count                      = var.router_count
  compartment_id             = var.compartment_ocid
  vcn_id                     = oci_core_vcn.lab.id
  cidr_block                 = local.far_cidr
  display_name               = "${local.deployment}-subnet-far"
  prohibit_public_ip_on_vnic = true
  security_list_ids          = [oci_core_security_list.sl.id]
}

resource "oci_core_instance" "router" {
  count               = var.router_count
  compartment_id      = var.compartment_ocid
  availability_domain = local.ad
  display_name        = "${local.deployment}-router-${format("%02d", count.index + 1)}"
  shape               = var.router_shape
  freeform_tags       = local.tags

  instance_options {
    are_legacy_imds_endpoints_disabled = true
  }

  dynamic "launch_options" {
    for_each = var.network_type != "" ? [var.network_type] : []
    content {
      network_type = launch_options.value
    }
  }

  shape_config {
    ocpus         = local.router_ocpus
    memory_in_gbs = coalesce(var.router_memory_gb, 2 * local.router_ocpus)
  }

  create_vnic_details {
    subnet_id              = oci_core_subnet.near[0].id
    assign_public_ip       = true
    skip_source_dest_check = true
  }

  source_details {
    source_type             = "image"
    source_id               = local.image
    boot_volume_size_in_gbs = 60
  }

  metadata = {
    ssh_authorized_keys = local.ssh_public_key
    user_data           = local.cloud_init
  }

  lifecycle {
    precondition {
      condition     = local.router_ocpus >= max(var.relay_ocpus, var.client_ocpus)
      error_message = "The router carries both directions: give it at least as many OCPUs as the largest relay or client host."
    }
  }
}

resource "oci_core_vnic_attachment" "router_far" {
  count        = var.router_count
  instance_id  = oci_core_instance.router[0].id
  display_name = "router-far"
  create_vnic_details {
    subnet_id              = oci_core_subnet.far[0].id
    assign_public_ip       = false
    skip_source_dest_check = true
    display_name           = "${local.deployment}-router-far"
  }
}

resource "oci_core_vnic_attachment" "client_far" {
  count        = var.router_count > 0 ? var.client_count : 0
  instance_id  = oci_core_instance.client[count.index].id
  display_name = "client-far"
  create_vnic_details {
    subnet_id        = oci_core_subnet.far[0].id
    assign_public_ip = false
    display_name     = "${local.deployment}-client-${format("%02d", count.index + 1)}-far"
  }
}

data "oci_core_vnic_attachments" "router_near" {
  count          = var.router_count
  compartment_id = var.compartment_ocid
  instance_id    = oci_core_instance.router[0].id
  filter {
    name   = "subnet_id"
    values = [oci_core_subnet.near[0].id]
  }
}

data "oci_core_private_ips" "router_near" {
  count   = var.router_count
  vnic_id = data.oci_core_vnic_attachments.router_near[0].vnic_attachments[0].vnic_id
}

data "oci_core_private_ips" "router_far" {
  count   = var.router_count
  vnic_id = oci_core_vnic_attachment.router_far[0].vnic_id
}

data "oci_core_private_ips" "client_far" {
  count   = var.router_count > 0 ? var.client_count : 0
  vnic_id = oci_core_vnic_attachment.client_far[count.index].vnic_id
}

// Attached after the far leg exists, since the table names it.
resource "oci_core_route_table" "far" {
  count          = var.router_count
  compartment_id = var.compartment_ocid
  vcn_id         = oci_core_vcn.lab.id
  display_name   = "${local.deployment}-rt-far"
  route_rules {
    destination       = local.lab_cidr
    network_entity_id = data.oci_core_private_ips.router_far[0].private_ips[0].id
  }
}

resource "oci_core_route_table_attachment" "far" {
  count          = var.router_count
  subnet_id      = oci_core_subnet.far[0].id
  route_table_id = oci_core_route_table.far[0].id
}

output "relay_public_ip" { value = oci_core_instance.relay[0].public_ip }
output "relay_private_ip" { value = oci_core_instance.relay[0].private_ip }
output "relay_public_ips" { value = oci_core_instance.relay[*].public_ip }
output "relay_private_ips" { value = oci_core_instance.relay[*].private_ip }
output "client_public_ips" { value = oci_core_instance.client[*].public_ip }
output "client_private_ips" { value = oci_core_instance.client[*].private_ip }
output "probe_public_ips" { value = oci_core_instance.probe[*].public_ip }
output "probe_private_ips" { value = oci_core_instance.probe[*].private_ip }

output "router_public_ips" { value = oci_core_instance.router[*].public_ip }
output "router_private_ips" { value = oci_core_instance.router[*].private_ip }
output "router_far_ips" { value = data.oci_core_private_ips.router_far[*].private_ips[0].ip_address }
output "client_far_ips" { value = data.oci_core_private_ips.client_far[*].private_ips[0].ip_address }

output "ssh_user" { value = var.os == "oraclelinux" ? "opc" : "ubuntu" }

output "ssh_key_file" {
  description = "Private key the drivers use to reach the hosts."
  value       = pathexpand(var.ssh_key_file)
}

output "instance_ids" {
  description = "For ./bin/testbed.sh stop|start, which power-cycle through the OCI CLI."
  value       = concat(oci_core_instance.relay[*].id, oci_core_instance.client[*].id, oci_core_instance.probe[*].id, oci_core_instance.router[*].id)
}

output "inventory" {
  description = "Feed this to the sweep driver."
  value = {
    relay   = oci_core_instance.relay[0].private_ip
    relays  = oci_core_instance.relay[*].private_ip
    clients = oci_core_instance.client[*].private_ip
    probes  = oci_core_instance.probe[*].private_ip
    ssh     = "ssh ${var.os == "oraclelinux" ? "opc" : "ubuntu"}@${oci_core_instance.relay[0].public_ip}"
  }
}
