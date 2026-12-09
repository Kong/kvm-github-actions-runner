locals {
  amd64_previous_image_version = "20261026.354"
  amd64_image_version          = "20261129.29"
  arm64_previous_image_version = "20261026.166"
  arm64_image_version          = "20261129.199"

  image_version          = var.arm64 ? local.arm64_image_version : local.amd64_image_version
  previous_image_version = var.arm64 ? local.arm64_previous_image_version : local.amd64_previous_image_version

  runner_version = "2.338.2"
}
