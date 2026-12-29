# Configuration format of qem-bot

Configuration, also known as metadata of qem-bot, is held in yaml files with one file per "product". Additionally, there is one special config file called `singlearch.yml` which contains a list of packages that exist only on a single architecture.
Configuration usually spans over multiple files. The default location accepted by qem-bot is `/etc/openqabot/`. All configuration files must have `.yml` or `.yaml` extension.

```bash
/etc/openqabot ❯❯❯ tree
.
├── singlearch.yml
├── leap154.yml
├── sles15sp3.yml
├── micro53.yml
...
```

Example of `singlearch.yml`:

```yaml
- packageone
- packagetwo
- onlyppcle
```

If an incident has a package from this list, a job is automatically marked as not requiring **aggregate**. That means the Incident can be approved without existing aggregate jobs.
Other YAML files contain the definition of **product** and data for either or both **aggregate** and **submissions**

## Central configuration: `config.yml`

An optional `config.yml` in the same directory holds settings shared across all products.

* `excluded_packages` - optional, list of package names (or first part of pkg name). A central blocklist applied to **every** product's incident and aggregate scheduling, in addition to any per-flavor or per-aggregate `excluded_packages`. Use this to keep a package (e.g. `kernel-livepatch-...`) out of scheduling everywhere without duplicating the key across files. A non-list value is logged as a warning and ignored.
* `channel_kinds` - optional, mapping of channel family names to their channel string prefixes. The families are `SLFO` (default `SUSE:SLFO` and `SLFO`), `UPDATES` (default `SUSE:Updates`) and `OPENSUSE` (default `openSUSE`, repository URLs only, openSUSE channels are never parsed from a submission). A prefix matches a channel string that equals it or continues with `:` or `-`, so `SLFO` does not match an `SLFOO` product; a channel string of no family is ignored, and an unknown family name is ignored with a warning. A family accepts a list or a single prefix. Set this only when a deployment uses other channel strings than the defaults:

```yaml
channel_kinds:
  SLFO:
    - SUSE:SLFO2
```


## Structure of a product definition

Contains unique identification of a **product**, common settings and `DISTRI` plus `VERSION` variables for openQA.

Example:

```yaml
product: leap155
settings:
  DISTRI: opensuse
  VERSION: '15.5'
  SOMETHING: 'something123'
  ELSE: 'ELSE123'
```

* `product` - mandatory and must be unique, no other config file can have the same product.
* `product_repo` - optional to use a specific product repo (e.g. `SLES-SAP` or `SLES-HA`) instead of the default derived from the PR (usually `SLES`)
* `product_version` - optional to override the product version (to use e.g. `16.0` instead of `15.99`)
* `settings` - mandatory mapping containing `key` : `value` which are used directly in job scheduling. Among these, the pairs `DISTRI` and `VERSION` are mandatory.

## Aggregate part of the configuration

Used to schedule multiple submissions in a product as one BUILD named **YYYYMMDD-{counter from 1}**. Jobs scheduled on this part of the config will have multiple vars `*_TEST_REPO` used to add Incident repositories.

Example:

```yaml
 aggregate:
  FLAVOR: Shiny-New-Flavour
  archs:
    - aarch64
    - s390x
  test_issues:
    BASE_TEST_ISSUES: Basesystem:17-SP5
    OS_TEST_ISSUES: Product-Linux:17-SP5
    SERVERAPP_TEST_ISSUES: Module-Server-Applications:17-SP5
    DESKTOP_TEST_ISSUES: Module-Desktop-Applications:17-SP5
    SDK_TEST_ISSUES: Development-Tools:17-SP5
    PCM_TEST_ISSUES: Public-Cloud:17-SP5
  onetime: true
```

* `aggregate` - self-explanatory, mapping containing all needed settings for the aggregate schedule of a given *product*
* `FLAVOR` - flavor used by the schedule, can be only once per product, mandatory
* `archs` - list of scheduled architectures, mandatory
* `test_issues` - mandatory, contains a mapping of `*_TEST_ISSUES`, which are used to decide which submissions to be scheduled in aggregate jobs. Values are `PRODUCT-IDENTIFICATION:VERSION`. `PRODUCT-IDENTIFICATION` as defined in OBS. `VERSION` same as `PRODUCT-IDENTIFICATION`, could use different versions for different `*_TEST_ISSUES`.
  * `OS_TEST_ISSUES` variable is implicit, always used by *os-autoinst-distri-opensuse*, contains identification of the base product.
  * All others contain modules, addons, and extensions used in this aggregate. First part of the key name must be the same (uppercase, os-autoinst-distri-opensuse will convert it to lowercase) as an addon, extension or module identification in `SCC_ADDONS` variable defined in the job template inside the openQA instance.
* `onetime` - optional key, boolean. By default, qem-bot sets it to `False`. When set to `True`, it limits the bot from scheduling this aggregate to only once per day.
* `packages` - optional, list of package names (or first part of pkg name). A submission must contain a package from this list to be included in the aggregate. Same semantics as the incidents `packages` key.
* `excluded_packages` - optional, list of package names, opposite of `packages`. A submission containing a package in this list is excluded from the aggregate. Same semantics as the incidents `excluded_packages` key.

Unrecognized aggregate keys are logged as a warning and ignored, so a misspelled key (e.g. `excluded_package` instead of `excluded_packages`) does not silently disable its intended effect.

## Incidents part of the configuration

Used to schedule jobs per incident. Scheduled jobs will have the BUILD **:INCIDENT_NR:shortest_package_name**. All needed links to the scheduled incident repositories are in the `INCIDENT_REPO` variable.

Example:

```yaml
incidents:
  FLAVOR:
    Some-Incident-Flavor:
      archs:
        - x86_64
        - aarch64
      issues:
         BASE_TEST_ISSUES: Basesystem:17-SP5
         OS_TEST_ISSUES: Product-Linux:17-SP5
         SERVERAPP_TEST_ISSUES: Module-Server-Applications:17-SP5
         DESKTOP_TEST_ISSUES: Module-Desktop-Applications:17-SP5
         SDK_TEST_ISSUES: Development-Tools:17-SP5
         PCM_TEST_ISSUES: Public-Cloud:17-SP5
      required_issues:
         - PCM_TEST_ISSUES
         - BASE_TEST_ISSUES
      aggregate_job: false
      aggregate_check_true:
         - KEYONE
      aggregate_check_false:
         - KEYTWO
         - KEYTHREE
      override_priority: 100
      versioned_by_submission: false
      params_expand:
        FOO: foo
        BAR: bar
      packages:
        - pkgone
        - pkgtwo
      excluded_packages:
        - pkgthree
        - pkgfour
    Other-Incident-Flavor:
      ...
```

* `incidents` mapping contains all settings for an incident schedule of a product.
* `FLAVOR` mapping containing FLAVORs and all settings needed to schedule them. FLAVOR itself maps 1:1 to an openQA FLAVOR
* `archs` - list of scheduled architectures, mandatory
* `issues` - mandatory, same rules as `test_issues` of aggregate
* `required_issues` - optional, contains a list of `issues` keys which must be part of the Incident to be scheduled. Without this key, any incident containing any target in `issues` will be scheduled in this FLAVOR.
* `aggregate_job` - optional, boolean value, by default is `true`. When set to `false` it indicates this FLAVOR doesn't need an aggregate job for approval.
* `aggregate_check_true` and `aggregate_check_false` - optional, list of keywords, used only with `aggregate_job: false`. Conditions to finely tune the need for Aggregate jobs for approval. Keywords are keys of variables used by job.
* `override_priority` - optional, integer. Overrides the default priority of the job. (default = 50, with modifiers for `*Minimal`, EMU and staging Incidents)
* `versioned_by_submission` - optional, boolean. Whether to include the submission type and ID in the `VERSION`.
* `packages` - optional, list of package names (or first part of pkg name). The incident must contain a package from this list to be scheduled into openQA.
* `excluded_packages` - optional, list of package names, opposite of `packages`. If the Incident contains a package in this list, it isn't scheduled.
* `params_expand` - flavor specific settings. Merged with `settings` dictionary. `params_expand` values take precedence over `settings`. `DISTRI` and `VERSION` cannot be configured with `params_expand`.

All optional keys can be omitted. By default qem-bot schedules Incidents for any matching `issue`, for any package in Incident, with computed job priority and with `aggregate_job: true`. Unrecognized per-flavor keys are logged as a warning and ignored, so a misspelled key (e.g. `excluded_package` instead of `excluded_packages`) does not silently disable its intended effect.

### Package matching (`packages`, `excluded_packages`)

Every package-matching list (per-flavor `packages`/`excluded_packages`, the aggregate equivalents, and the central `excluded_packages`) uses the same rule: by default an entry matches a package by **prefix** (e.g. `kernel-livepatch` matches `kernel-livepatch-SLE16-RT_Update`). Prefix an entry with `=` to require an **exact** match instead (e.g. `=kernel-default` matches `kernel-default` but not `kernel-default-devel`). The package `kernel-livepatch-tools` never matches, so a broad `kernel-livepatch` entry does not catch the generic tooling package.

## Advanced Configuration: Concatenating Lists with !concat

For complex configurations where several products or flavors share similar package lists or architectures, `qem-bot` supports a custom YAML tag `!concat`. This tag allows you to merge multiple lists (usually defined as anchors) into a single one.

### Syntax
`packages: !concat [*list_alias, *another_alias, single-package]`

### Example
You can define fragments (starting with `.` to be ignored by the parser) and then merge them where needed:

```yaml
.kernel_common: &kernel_common
  - kernel-source
  - kernel-macros

.kernel_azure_specific: &kernel_azure
  - kernel-azure
  - kernel-azure-devel

product: SLES15SP5
incidents:
  FLAVOR:
    Server-DVD-Azure:
      packages: !concat [*kernel_common, *kernel_azure, azure-hv-drivers]
```

### Constraints
* The `!concat` tag must be followed by a YAML sequence (list).
* It is currently only supported within product metadata configuration files and not in other configuration files like `singlearch.yml` or `products.yml`.

## Structure of product definitions for product increments
The `increment-approve` command uses a different configuration format than
described above. It reads its increment definitions from the
`product_increments` key of the config file (or directory) specified via the
global `--configs` option, so they can be kept together with the product
metadata, e.g. `qem-bot --configs /path/to/config.yaml increment-approve`. If no
increment definitions are found there, the configuration is taken from CLI
arguments instead, see `qem-bot increment-approve -h` for details. A config
file can contain one or more increment definitions, e.g.:

```
product_increments:
- distri: opensuse
  project_base: openSUSE:Factory
  build_regex: '…'
  build_listing_sub_path: product
  product_regex: '^openSUSE-.*'
  settings:
    FOO: bar
  archs:
  - aarch64
  - x86_64
  reference_repos:
    SLES: SUSE/Products/SLE-Product-SLES/16.0/product
    SLES-SAP: SUSE/Products/SLE-Product-SLES-SAP/16.0/product
    SLE-HA: null
  publish_to_dashboard: true
  packages:
  - foo
  - bar
  additional_builds:
   - build_suffix: kernel-livepatch
     regex: 'kernel-livepatch-(?P<kernel_version>[^-]+(?:-[^-]+)?)(?:-(?P<kind>rt))?$'
     settings:
      FLAVOR: Base-RT-Updates
      KGRAFT: '1'
  - build_suffix: …
    regex: …
    settings:
      …
- distri: sle
  …
```

Note that this example just contains dummy values. As you can see you can
specify multiple increment definitions, each with their own project on OBS to
monitor for new increment requests. The fields `archs` and `packages` allow
filtering similar to what is possible for incidents.

* `reference_repos` - optional mapping of code stream names (derived from the openQA `FLAVOR` parameter) to OBS project/repository paths or full URLs. When specified, the bot will use these repositories as the base for computing the package diff for that code stream. For product increments following a directory-based structure (like SLFO), the bot automatically augments the build paths with the channel name (original flavor), version, repository suffix, and architecture. This is particularly useful for cases where the base might differ per code stream. The reference mapping keys also define which channels will be included in the `INCREMENT_REPO` variable. If the reference repository URL is `null`, the channel will only be added to `INCREMENT_REPO` and package diff will be skipped.
- `publish_to_dashboard` - optional boolean, default `false`. When `true`, the open increment request of this definition is published to the QEM dashboard as an `increment` incident, see [Dashboard publication](#dashboard-publication).

### Filtering logic for product increments
When computing package diffs and determining additional builds, the following packages are automatically skipped:
* Initial livepatches (version matching `1` or `1.*`).
* Source and NoSource architectures (`src` or `nosrc`).

### Priority of product increment jobs
When `reference_repos` are configured, `qem-bot` derives the openQA `_PRIORITY` of
a product increment from the updates it contains, i.e. from the submissions the
dashboard still lists as pending release (merged and released updates are not
returned by the dashboard API at all, so they cannot pin a later increment).
Every such submission whose packages appear in the repository diff for the same
product version drives the priority of the increment:

```
openQA priority = QEM_BOT_PI_PRIORITY_OFFSET - max included priority // QEM_BOT_PI_PRIORITY_SCALE
```

With the defaults (420 and 5) the increment of routine content lands at 380 to
420, behind the incidents and aggregates of the same content, while an urgent
update (SMELT priority 1500) still moves the increment to 120. The derived value
applies to the base product and to every product of `additional_builds`. A
`_PRIORITY` in `settings` overrides it. When the dashboard is unavailable the
anchor of the band (420 with the defaults) applies instead of openQA's default
of 50, so an outage cannot make increments preempt the maintenance queue. Only
without a reference repository diff is no `_PRIORITY` sent at all. Already
queued increment jobs are not reprioritized.

### Behavior of `increment-approve` command
`qem-bot` will go through all listed product increments. This is the sequence for
the example configuration above:

1. The OBS project `openSUSE:Factory:ToTest` is checked for open increment
   requests and only continue with the next steps if there is one.
2. The `product` subdirectory (as specified via `build_listing_sub_path`) of the
   download repository is checked for files matching `build_regex` to determine
   the available `FLAVOR` and `ARCH` values and the `BUILD` number.
    * `build_listing_sub_path` and `build_regex` govern build/ISO discovery.
    * The `DISTRI` variable is taken as-is from the config, e.g. here `DISTRI`
      will always be `opensuse` or `sle`.
    * The product name is also deduced via `build_regex` and then matched
      against `product_regex`. The increment definition is only considered when
      the `product_regex` matches.
3. A diff between the repositories resolved via `reference_repos` is computed.
    * The package names listed in `pacakges` are matched against the diff.
      The regular scheduled product will be created only if the `packages` list
      is empty or at least one of the package names was found in the diff.
    * The regexes specified under `additional_builds` are matched against
      packages which have changed in the product increment. For each match, an
      additional scheduled product gets created with the specified `build_suffix`
      and `settings`. For instance, here an additional scheduled product with
      settings like `BUILD=1234-kernel-livepatch` and `FLAVOR=Base-RT-Updates`
      would be created if a package like `kernel-livepatch-6_12_0-160000_5-rt`
      is added/changed by the product increment.
4. openQA is checked for a scheduled product matching the settings determined in
   the previous step.
    * If there is no scheduled product `qem-bot` won't approve the increment
      request. If `--schedule` is specified a new scheduled product will be
      created.
    * If there is a scheduled product `qem-bot` will determine whether all jobs
      look good and accept the increment request.
5. `qem-bot` will then go back to step 1 but this time check whatever OBS
   project has been specified for `sle`.

### Dashboard publication
For increment definitions with `publish_to_dashboard: true`, `increment-approve`
publishes the newest open request per build project to the QEM dashboard as an
incident of type `increment`. The existing `/blocked` page then lists it next to
submissions, with the same team filter (`group_names`) and priority ordering.
The reported priority is the highest priority of the included submissions, or
`0` when no reference repository diff was computed.

Each run rewrites the published state in this order: all open requests in one
batch, then their incident settings, then their openQA jobs with failed and
stopped jobs first. Jobs that left a request are marked obsolete. The request
is marked `approved` only when the bot approved it during the same run.

Publication is best effort and is skipped with `--dry` (which logs the payloads)
or `--request-id`. If any enabled build listing or OBS request lookup fails, no
request batch is synced so an existing open increment is never deactivated.
Publication stops after a failed request sync, three failed writes or a 60
second time budget. A failed publication after successful approvals exits with
code `75` so CI can surface it as a warning; any approval error keeps its
existing exit code.

False positives are waived with openQA's `force_result`; `@review:acceptable_for`
remarks have no effect on increment incidents.

## Global Configuration (Environment Variables)

In addition to the YAML configuration files, `qem-bot` can be configured via
environment variables. These are useful for setting up connections to external
services and tweaking global behavior.

For a full list of available environment variables and their default values, please
refer to the source code in [openqabot/config.py](../openqabot/config.py).

Job priority variables:

| Variable | Default | Meaning |
| --- | --- | --- |
| `QEM_BOT_DEFAULT_PRIO` | `50` | openQA priority for submissions without a submission priority. `override_priority` is interpreted relative to this value. |
| `QEM_BOT_PRIORITY_OFFSET` | `375` | Base of the openQA priority: openQA priority = offset minus the submission priority divided by the scale, rounded down. |
| `QEM_BOT_PRIORITY_SCALE` | `2` | Divisor applied to the submission priority in the formula above. |
| `QEM_BOT_AGGREGATE_PRIORITY_OFFSET` | `320` | Base of the openQA priority for aggregate tests: openQA priority = offset minus the maximum submission priority divided by the scale, rounded down. |
| `QEM_BOT_AGGREGATE_PRIORITY_SCALE` | `5` | Divisor applied to the maximum submission priority in aggregate tests. |
| `QEM_BOT_PI_PRIORITY_OFFSET` | `420` | Base of the openQA priority for product increments: openQA priority = offset minus the maximum priority of the included updates divided by the scale, rounded down. |
| `QEM_BOT_PI_PRIORITY_SCALE` | `5` | Divisor applied to the maximum included update priority in product increments. |
| `QEM_BOT_MIN_PRIO_DELTA` | `5` | Smallest difference between the stored and the recomputed openQA priority that triggers rewriting still scheduled jobs. `0` rewrites on any difference. |

The priority computed at scheduling time is re-applied to jobs that are still
scheduled when `submissions-run` or `full-run` runs again, so a later SMELT or
Gitea priority change reaches the openQA queue without rescheduling. Only jobs
of the same build, flavor, architecture, version and repository hash are
touched, development groups are skipped, aggregate tests and jobs created by
`gitea-trigger` are not covered, and `--ignore-onetime` disables the
reprioritization together with the scheduling. openQA's own priority penalties
for long-running and resource-heavy jobs (shown in the job as
`_PRIORITY_EXPLANATION`) are preserved, only their difference to the stored
base priority is applied. The reprioritization runs only against the main
openQA instance and is applied all or nothing: a failed openQA write or
dashboard update restores the jobs already changed, so the next run retries
the whole context instead of shifting it twice. A `--dry` run logs the planned
changes instead.
