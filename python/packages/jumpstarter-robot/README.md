# Robot Framework

`jumpstarter-robot` connects [Robot Framework](https://robotframework.org/)
test runs to Jumpstarter {term}`exporter`s. The package makes keywords from
the client class of each driver, such as `Dut Power On` and `Storage Flash`.
It also gives keywords for {term}`lease`s, driver streams and port forwards.

A generator writes a client resource file for each exporter. Your editor reads
this file and shows each keyword. A lease is not necessary.

For a step-by-step introduction, refer to the
[Robot Framework](../../../getting-started/guides/robot-framework.md) guide.

## Installation

```{code-block} console
:substitutions:
$ pip3 install --extra-index-url {{index_url}} jumpstarter-robot
```

Install the driver packages of your exporter in the same environment. The
keywords come from the client classes of these packages.

## Libraries

The package has four Robot Framework libraries. A client resource imports
`Jumpstarter`, `Session` and `Driver`. A test file can also import them
directly. `Lease` declares a lease of several exporters.

### `jumpstarter_robot.Jumpstarter`

This library gives the keywords for sessions, leases and driver access. Refer
to [Keywords](#keywords). If the import has arguments, it declares a session.
If the import has no arguments, it only gives the keywords.

| Argument | Default | Description |
| --- | --- | --- |
| `exporter_config` | | A local exporter config. Give a path, or an alias from `jmp config exporter list`. The test run starts this exporter in its own process ({term}`local mode`). |
| `selector` | | The {term}`label selector` of the lease, such as `board=rpi4`. |
| `exporter_name` | | The name of the exporter of the lease. |
| `lease_name` | | The name of an existing lease. The test run does not release this lease. |
| `config` | | The client config for leases. Give an alias from `jmp config client list`, a YAML path, or `env`. |
| `session` | `default` | The name of the session that these arguments declare. |
| `duration` | `30 minutes` | The duration of a new lease, as a Robot Framework time string. |
| `acquisition_timeout` | | The maximum time to wait for a new lease. |
| `allow_disabled` | `False` | `True` also permits an exporter that an administrator disabled. |
| `auto_import` | `True` | `True` imports a `Driver` library for each driver after the session connects. Refer to [Use without a client resource](#use-without-a-client-resource). |
| `on_lease_end` | | What to do when a lease ends during the test run: `fatal` or `fail`. Refer to [When a lease ends](#when-a-lease-ends). |
| `release_grace` | `1 s` | The time to wait after the release of a lease. The exporter then sees the release before the next lease. |
| `reuse_lease` | `True` | `True` uses an active lease of this client that has the same selector. Refer to [Use an active lease again](#use-an-active-lease-again). |

Robot Framework ignores a second import of a library that has different
arguments. Thus one `Jumpstarter` import declares one session at most. Use
`jumpstarter_robot.Session` to declare more sessions.

### Use without a client resource

With `auto_import`, the library connects when Robot Framework imports it.
Then it imports a `Driver` library for each driver of the exporter. The
keyword names are the same as in a client resource (`Dut Power On`).

```robotframework
*** Settings ***
Library    jumpstarter_robot.Jumpstarter    exporter_config=${CURDIR}/exporter.yaml

*** Test Cases ***
Discover
    ${drivers}=    List Drivers
    Dut Power On
```

`Acquire Lease` and `Start Local Exporter` also import the driver keywords of
the session that they open.

If two sessions have a driver with the same prefix, the second session adds
its name to the prefix (`Sim Dut Power On`). `List Driver Keywords` gives the
names in use.

These keywords exist only during the test run. Your editor cannot show them.
Make a client resource if you want completion in your editor.

### `jumpstarter_robot.Session`

This library declares one session with a name. A client resource uses it, and
thus one test file can declare many sessions:

```robotframework
Library    jumpstarter_robot.Jumpstarter
Library    jumpstarter_robot.Session    rpi4    selector=board=rpi4
...    AS    session.rpi4
```

The first argument is `name` (default `default`). The other arguments are the
same as the session arguments of `Jumpstarter`: `exporter_config`, `selector`,
`exporter_name`, `lease_name`, `config`, `duration`, `acquisition_timeout`,
`allow_disabled`, `release_grace`, `reuse_lease` and `on_lease_end`. Here,
`on_lease_end` applies only to this session.

An empty value (`${EMPTY}`) is the same as no value.

Each session gets two keywords that have its name. For the session `rpi4`:

| Keyword | Description |
| --- | --- |
| `Connect Rpi4 Session` | Opens the session immediately and returns the exporter name. |
| `Release Rpi4 Session` | Closes the session. If the session got its lease with `Acquire Lease`, this also releases the lease. |

### `jumpstarter_robot.Lease`

Declares one lease with members: several exporters leased together from a
lease template, each under its role. Every role that has an exporter is a
session named after the role (see
[Leases with members](#leases-with-members)):

```robotframework
Library    jumpstarter_robot.Jumpstarter
Library    jumpstarter_robot.Lease    headunit-phone    AS    lease.bench
Library    jumpstarter_robot.Lease    headunit-phone    without=camera    phone=model=pixel-9    duration=1 hour
```

| Argument | Default | Description |
| --- | --- | --- |
| `template` | | The lease template to lease from. It names the roles, the exporters each may get and the forwards between them |
| `name` | the template | How keywords name this lease (`lease=`), when a suite has several |
| `without` | | Optional roles to leave out: a list, or names separated by commas |
| `lease_name` | | Existing lease to attach to; it is never released by the run |
| `config` | | Client config to attach to or acquire the lease with, as for `Jumpstarter` |
| `duration` | the template's | Lease duration, as a Robot Framework time string |
| `acquisition_timeout` | | How long to wait for the lease to be acquired |
| `release_grace` | `1 s` | Pause after releasing the lease |
| `reuse_lease` | `True` | Attach to an active lease of this client from the same template (see [Leases with members](#leases-with-members)) |
| `on_lease_end` | | `fatal` or `fail`, for every role of this lease; it defaults to the run's policy |
| `selectors` | | A dictionary of role and selector, for a role whose name is one of the arguments above |
| `<role>=<selector>` | | Narrow one role to exporters that also match the selector: `phone=model=pixel-9` |

Each lease gets two keywords named after it; for the lease `headunit-phone`:

| Keyword | Description |
| --- | --- |
| `Connect Headunit Phone Lease` | Attach to the lease now and return its name; otherwise it opens when a keyword first needs one of its roles. It never acquires a lease |
| `Release Headunit Phone Lease` | Disconnect every role, releasing the lease if it was acquired here |

### `jumpstarter_robot.Driver`

This library gives the keywords of one driver. It reads the keywords from the
client class of the driver. Thus libdoc and your editor can list them without
a lease.

During a test run, the library connects to the driver at `path` when you call
the first keyword. It also makes sure that the driver has the correct client
class.

```robotframework
Library    jumpstarter_robot.Driver    dut.power    client=jumpstarter_driver_power.client.PowerClient
...    prefix=Dut Power    session=default    AS    dut.power
```

| Argument | Default | Description |
| --- | --- | --- |
| `path` | `""` | The path of the driver in the exporter tree, with dots. `dut.power` is `client.dut.power` in Python. An empty path is the root. |
| `client` | | The client class, as `package.module.Class` or `package.module:Class`. |
| `prefix` | words of `path` | The words at the start of each keyword name. With an empty prefix, the keyword is only the method name. |
| `session` | the session of the test file | The session of the driver. |
| `required` | `True` | `False` identifies an optional driver. If the exporter does not have it, the error message says that the driver is optional. |
| `methods` | | The shell driver methods that get their own keywords. Separate the names with commas. |
| `role` | | Makes this library a role library. `Bind Driver` and `Use Device` connect a role library to a different driver. |
| `include` | | Glob patterns. The library makes keywords only for the client members that match. |
| `exclude` | | Glob patterns. The library makes no keywords for the client members that match. |
| `max_items` | `1000` | The default maximum number of items that a stream keyword returns. |

#### Keyword names

A keyword name is the prefix and then the words of the method name. The
generator uses the full path of the driver as the prefix.

| Driver path | Method | Keyword |
| --- | --- | --- |
| `dut.power` | `cycle` | `Dut Power Cycle` |
| `storage` | `flash` | `Storage Flash` |

To use a different prefix, set an alias. An alias replaces all words of the
path. For example, the alias `Device Power` for `dutlink.power` gives
`Device Power On`.

With `roles = true`, a role library uses the name of the role as its prefix.
The role `power` gives `Power On`.

You can also use the full name of Robot Framework, with the `AS` name of the
library: `rpi4.dutlink.power.Dutlink Power Cycle`.

The library makes keywords from client members as follows:

| Member | Keyword |
| --- | --- |
| Method | `<Prefix> <Method Words>`. The signature gives the arguments, defaults and types. The docstring gives the documentation. |
| Generator (a stream) | The same name. The keyword returns a list of `max_items` items at most. Then it stops the stream. |
| Property | `Get <Prefix> <Name>`. |
| Context manager | No keyword. Use `Open Driver Context`. |
| `async` method | No keyword. |
| Shell driver | `<Prefix> Run Method`, and one keyword for each method in `methods`. Positional arguments go to the method. Named arguments become environment variables. `expected_rc` (default `0`, or `any`) is the return code that the keyword expects. |

The library converts each argument to the type in the type hint. For a
pydantic model or a dataclass, you can give a dictionary or a JSON string.

A result that is a pydantic model or a dataclass becomes a dictionary. You can
read its values as attributes (`${result.stdout}`). The library saves an image
in the output directory and returns its path.

Each keyword has the tags `jumpstarter`, `driver:<path>` and
`class:<ClientClass>`, and the tags of its `@keyword` decorator.

## Sessions and leases

A session is the connection to the drivers of one exporter. A test run gets a
lease in one of three ways:

1. **You make the lease before the test run.** Use
   `jmp create lease -l board=rpi4 --duration 4h`. The session then finds the
   lease by its name or by its selector.
2. **You use `jmp shell`.** With
   `jmp shell --selector board=rpi4 -- robot ...`, each session uses the lease
   of the shell.
3. **The tests get the lease.** Use `Acquire Lease`, for example in the suite
   setup of an `__init__.robot` file. Only this keyword gets a new lease.

### How a session opens

A session opens when the first keyword uses it. It uses the first source that
applies:

1. The exporter of the `jmp shell` (`JUMPSTARTER_HOST`). In a shell, each
   session uses this exporter.
2. A lease name: `lease_name`, or the `JMP_LEASE` environment variable.
3. An active lease of the client config that has the same `selector` or
   `exporter_name`.
4. `exporter_config`: the test run starts this exporter in its own process
   ({term}`local mode`). This is not a lease.

A session does not get a new lease when it opens. If the session has a
`selector` and there is no lease with that selector, the keyword fails. The
error message gives the three ways to get a lease.

### `Acquire Lease`

`Acquire Lease` connects a session in the same way. But if there is no lease
name and no lease with the same selector, it gets a new lease.

- For a session that has only an `exporter_config`, it starts that exporter
  and returns no lease name. Thus the same suite setup operates with local
  drivers and with a lab.
- For a session that is connected, it returns the lease of that session. If
  you give a different `selector`, `exporter_name` or `lease_name`, it fails.

`Acquire Lease` uses the arguments of the session import. The arguments that
you give replace those values.

### Which session a keyword uses

A keyword without a `session` argument uses the first of these:

1. The session that `Switch Session` set. This stays set until the end of the
   test file that called it.
2. The only session that the test file declares.
3. The session `default`.

Thus a test file that imports one client resource does not give a session
name.

### Which client config a session uses

A session uses the first of these:

1. The `config` argument of the import or of `Acquire Lease`.
2. The client config from `JMP_ENDPOINT`, `JMP_TOKEN` and the other `JMP_*`
   environment variables, if they are complete.
3. The current client of `jmp config client use`.

This is the same sequence that the `jmp` command uses.

`config=env` uses only the environment variables.

### When the test run releases a lease

The test run releases a lease that `Acquire Lease` got. This occurs when the
session closes:

- at the end of the test run
- with `Release Lease`
- with `Stop Local Exporter`
- with `Release <Name> Session`

The test run does not release a lease that it did not get: a lease from
`lease_name`, from `JMP_LEASE`, from `jmp shell`, or an active lease that it
found.

A `[Timeout]` or Ctrl-C stops a session that waits for a lease. The test
fails.

`robot --dryrun` does not connect, get a lease or start an exporter.

### Scope of port forwards and driver contexts

Port forwards and driver contexts have a `scope`: `test`, `suite` or `global`
(the full test run). They close at the end of the scope, or before their
session closes. If you set the scope `test` in a suite setup, the scope is the
suite.

### Leases with members

A lease template leases several exporters together: a phone and a head unit,
a board and its test equipment. The template names each exporter by role and
says what connects them (its forwards). One lease holds all of them, so a
suite gets all of its devices or none, and the exporters, not the test
runner, carry what goes between the devices.

Each role of the lease that has an exporter is a session named after the
role. Everything that takes a `session` takes a role: `session=phone` on a
`Driver` library, `Get Driver`, `Call Driver`, `Open ADB Device`,
`Start Appium`, `Switch Session`. The lease is acquired and released as a
whole:

```robotframework
*** Settings ***
Documentation     A phone and a head unit, leased together. The lease joins their Bluetooth radios.
Library           jumpstarter_robot.Jumpstarter    auto_import=False
Library           jumpstarter_robot.Lease    headunit-phone    duration=30 minutes    AS    lease.bench
Library           jumpstarter_robot.Driver    power    client=jumpstarter_driver_power.client.PowerClient
...               prefix=Phone Power    session=phone    AS    phone.power
Library           jumpstarter_robot.Driver    power    client=jumpstarter_driver_power.client.PowerClient
...               prefix=Head Unit Power    session=headunit    AS    headunit.power
Suite Setup       Lease The Phone And The Head Unit
Suite Teardown    Release Lease


*** Keywords ***
Lease The Phone And The Head Unit
    Acquire Lease
    Phone Power On
    Head Unit Power On
    Wait Until Forward Is Listening    bt    timeout=2 min


*** Test Cases ***
Both Devices Are In The Lease
    Role Should Be Bound    phone
    Role Should Be Bound    headunit
    ${phone}=    Get Exporter Name    session=phone
    ${head unit}=    Get Exporter Name    session=headunit
    Should Not Be Equal    ${phone}    ${head unit}

The Lease Joins The Radios
    Forward Should Be Listening    bt
    ${bt}=    Get Forward    bt
    Should Be Equal    ${bt.endpoints}    ${{['phone.bluetooth', 'headunit.bluetooth']}}
    Lease Should Have No Lost Roles
```

A suite gets such a lease in the same three ways as a lease of one exporter:

1. **A lease created outside the run**, such as with
   `jmp create lease -t headunit-phone --duration 4h`. The first
   keyword that needs a role attaches to it: by name (`lease_name` or
   `JMP_LEASE`), else to this client's active lease from the same template,
   without the same roles, and with the labels of every role the import
   narrows. A lease another lease of the run already holds is not shared.
   The run never releases a lease it attached to.
2. **`jmp shell`** on a lease with members (`JMP_LEASE_MEMBERS`): every role
   of the shell's lease is a session, whatever the suite declares, and
   `Acquire Lease` returns the shell's lease. A suite that declares one
   session for each device (`session=phone`, `session=headunit`) runs
   unchanged in such a shell when its session names are the roles.
3. **`Acquire Lease`**, which requests the lease when there is none to attach
   to and releases it at the end of the run or with `Release Lease`. With one
   `Lease` library in the suite, `Acquire Lease` alone means that lease;
   `lease=` names one of several and `session=` may name any of its roles.
   Without a `Lease` library, `Acquire Lease    template=headunit-phone` is
   enough: with `auto_import`, each role's drivers get keywords that start
   with the role, such as `Phone Power On` and `Headunit Power On`.

`Release Lease` for one role, or with `lease=`, disconnects every role of the
lease. A role cannot have the name of a session that is already open.

A new lease is `Ready` only when every required role has an exporter and
every forward is up, so `Acquire Lease` fails with the cause when a member is
lost or a forward fails while it waits. A lease the run attaches to is taken
as it is, which may be degraded:

- A role that lost its exporter is still a session. Its keywords fail with
  the role and the reason, and the keywords of the other roles work.
  `Get Lost Roles`, `Role Should Be Bound` and
  `Lease Should Have No Lost Roles` read this, and `Get Lease Members` lists
  every role with its state: `Bound`, `Lost` or `Omitted` (an optional role
  without an exporter, which is not a session). A lost member does not end
  the lease, so `on_lease_end` does not apply to it.
- A forward is `Pending`, `Listening`, `Connected`, `Failed` or `Disabled`.
  `Wait Until Forward Is Listening` and `Forward Should Be Listening` pass
  for `Listening` and `Connected`, and fail with the cause for `Failed`.
  `Disabled` means one of the forward's members is not in this lease, such
  as a role left out with `without`: these keywords fail for it by default,
  and `on_disabled=skip` skips the test instead, or `on_disabled=pass` goes
  on. `Forward Should Be Disabled` checks for it.

The forwards replace relays that a suite would otherwise run itself, such as
a library that copies Bluetooth or TCP traffic between two sessions: the
suite only waits for the forward and then uses the devices.

### Use an active lease again

With `reuse_lease` (the default), a session looks for an active lease of the
client. The session must have a `selector` or an `exporter_name`, and no lease
name. The session uses a lease when all of these are true:

- The client owns the lease, or the lease is shared with the client.
- The selector of the lease is equivalent to the selector of the session. The
  labels can be in a different sequence. `a!=x,a!=y` is the same as
  `a notin (x,y)`. A selector with more or fewer labels is not equivalent.
- For a session with an `exporter_name`, the lease is for that exporter.

If more than one lease applies, the session uses the lease that started last.
The test run shows
`Jumpstarter: reusing lease <name> for session '<session>'`.

If the session cannot list the leases, it writes a warning. Then
`Acquire Lease` gets a new lease, and a session that opens without
`Acquire Lease` fails.

In one test run, two sessions do not use the same lease. Thus two sessions
with the same selector each get their own exporter.

Each Robot Framework process has its own leases. With a parallel runner such
as pabot, two processes can find the same active lease. To prevent this, give
the processes different selectors, or set `reuse_lease=False` on the import,
or use `Acquire Lease    reuse=False`.

### When a lease ends

A lease can end, move to a different client, or be revoked during the test
run. By default the test run stops (`fatal`). With `on_lease_end=fail`, only
the keyword fails.

Put the setting in the `__init__.robot` file of the test directory:

```robotframework
*** Settings ***
Library    jumpstarter_robot.Jumpstarter    on_lease_end=fail
```

A `Jumpstarter` import with this argument sets it for the full test run. An
import without the argument does not change it. If two imports give different
values, the last value applies and the library writes a warning.

`on_lease_end` on a `Session` import applies only to that session.

## Keywords

The `Jumpstarter` library gives these keywords. For the full documentation of
each keyword, run
`python -m robot.libdoc jumpstarter_robot.Jumpstarter jumpstarter.html`.

### Sessions and leases

| Keyword | Arguments | Description |
| --- | --- | --- |
| `Acquire Lease` | `selector=None, exporter_name=None, lease_name=None, config=None, duration=None, acquisition_timeout=None, allow_disabled=False, session=None, reuse=None, template=None, without=None, lease=None, **member_selectors` | With `template`, gets a lease with members: each role becomes a session. Otherwise connects the session to a lease. Gets a new lease if no active lease applies. |
| `Connect To Shell Session` | `session=None` | Uses the `jmp shell` that started this test run. Returns the exporter name. |
| `Get Exporter Labels` | `session=None` | Returns the labels of the exporter as a dictionary. |
| `Get Exporter Name` | `session=None` | Returns the name of the exporter. |
| `Get Lease Name` | `session=None` | Returns the lease name, or None for a local exporter. |
| `Lease Should Be Active` | `session=None` | Fails if the session is not connected or its lease ended. |
| `Release Lease` | `session=None, lease=None` | Closes the session. Releases the lease if `Acquire Lease` got it. A role of a lease with members releases the whole lease. |
| `Start Local Exporter` | `exporter_config, session=None` | Starts a local exporter config in this process and connects to it. |
| `Stop Local Exporter` | `session=None` | Stops the exporter of the session and closes the session. |
| `Switch Session` | `session` | Sets the session that keywords use by default. Returns the session that was set before. |

### Members of a lease

For a lease with members (see [Leases with members](#leases-with-members)).
`lease` names the lease when the suite has several.

| Keyword | Arguments | Description |
| --- | --- | --- |
| `Get Lease Members` | `lease=None` | Return the members of a lease, one for each role (``role``, ``state``, ``exporter``, ``labels``, ``reason``, ``message``), and log them as a table. |
| `Get Lease Roles` | `lease=None` | Return the roles of a lease with members, including the ones without an exporter. |
| `Get Lost Roles` | `lease=None` | Return the roles of a lease that lost their exporter; empty when none did. |
| `Lease Should Have No Lost Roles` | `lease=None` | Fail when a role of the lease lost its exporter, with every lost role and its reason. |
| `Role Should Be Bound` | `role, lease=None` | Fail unless ``role`` of the lease has an exporter to use. |

`Get Exporter Name`, `Get Exporter Labels` and `Get Lease Name` take a role
as their `session`, also for a role that lost its exporter.

### Forwards of a lease

| Keyword | Arguments | Description |
| --- | --- | --- |
| `Forward Should Be Disabled` | `name, lease=None` | Fail unless the forward ``name`` is ``Disabled``; returns why it is. |
| `Forward Should Be Listening` | `name, lease=None, on_disabled=fail` | Fail unless the forward ``name`` is up: ``Listening`` or ``Connected``. |
| `Get Forward` | `name, lease=None` | Return the forward ``name`` of the lease: its state, message, endpoints and ends. |
| `Get Forward Endpoints` | `name, lease=None` | Return the ports the forward ``name`` connects, each as ``role.port``. |
| `Get Forward Message` | `name, lease=None` | Return why the forward ``name`` is ``Failed`` or ``Disabled``; empty when there is no cause. |
| `Get Forward State` | `name, lease=None` | Return the state of the forward ``name``, read from the lease now. |
| `List Forwards` | `lease=None` | List the forwards of the lease, as `Get Forward` returns them, and log them as a table. |
| `Wait Until Forward Is Listening` | `name, timeout=60 s, lease=None, on_disabled=fail` | Wait until the forward ``name`` is ``Listening`` or ``Connected``; returns the state. |

The state is read from the lease when a keyword asks, at most once a second.
Inside `jmp shell` it is read with the current client config; without one,
it is the state the forward had when the shell started.

### Driver access

| Keyword | Arguments | Description |
| --- | --- | --- |
| `Bind Driver` | `library, path` | Connects the role library with the `AS` name `library` to the driver at `path`. |
| `Call Driver` | `path, method, *args, session=None, **kwargs` | Calls a client method by its driver path. This includes methods that have no keyword. |
| `Get Driver` | `path, session=None` | Returns the Python client of a driver, for `Call Method` and Python keywords. |
| `List Driver Keywords` | `path="", session=None` | Returns the keyword names of the driver at `path`. |
| `List Drivers` | `session=None` | Lists the drivers of the session and their client classes. |
| `Use Device` | `device, session=None` | Connects each role library to its driver below `device`. |

### Driver contexts, streams and properties

| Keyword | Arguments | Description |
| --- | --- | --- |
| `Close All Driver Contexts` | | Closes all open driver contexts. The last context closes first. |
| `Close Driver Context` | `alias=None` | Closes one driver context. Without `alias`, closes the last context. |
| `Collect Driver Stream` | `path, method, *args, count=None, timeout=10s, driver_method=None, session=None` | Reads a driver stream for `count` items or for `timeout`. Then stops the stream. |
| `Get Driver Context Value` | `alias=None` | Returns the value that `Open Driver Context` returned. |
| `Get Driver Property` | `path, name, session=None` | Returns a property of the driver client at `path`. |
| `Open Driver Context` | `path, method, *args, alias=None, scope=suite, session=None, **kwargs` | Starts a client method that is a context manager and keeps it open. |
| `Open Port Forward` | `path, local_port=0, method=connect, alias=None, scope=suite, session=None` | Connects a local TCP port to the byte stream of a driver. Returns `host:port`. |
### Appium

These keywords need the `appium` extra:
`pip install "jumpstarter-robot[appium]"`.

`Start Appium` connects a local HTTPS port to the Appium server of a target.
It returns a dictionary with `url`, `capabilities`, `ca_file` and `alias`.
Give the `url` and the `capabilities` to the `Open Application` keyword of
[AppiumLibrary](https://github.com/serhatbolsu/robotframework-appiumlibrary):

```robotframework
*** Settings ***
Library     AppiumLibrary
Resource    client.resource

*** Test Cases ***
Settings Opens
    ${appium}=    Start Appium    phone.appium
    Open Application    ${appium.url}    &{appium.capabilities}
    ...    appium:appPackage=com.android.settings
    [Teardown]    Run Keywords    Close All Applications    AND    Stop Appium
```

| Keyword | Arguments | Description |
| --- | --- | --- |
| `Start Appium` | `path=appium, port=0, alias=None, scope=global, session=None` | Connects a local HTTPS port to the Appium of the driver at `path`. Returns its URL and capabilities. |
| `Stop Appium` | `alias=None` | Closes the local port. Close the applications first with `Close All Applications`. |
| `Upload App` | `path, file, session=None` | Sends an application file to the Appium at `path`. Returns a token for `appium:app`. |

The exporter starts Appium when you call `Start Appium` the first time. If you
call `Start Appium` again for the same driver, it returns the same server.
The local port closes at the end of `scope`, when the session closes, or with
`Stop Appium`.

### ADB

These keywords need the `android` extra:
`pip install "jumpstarter-robot[android]"`. The `mobile` extra installs
`android` and `appium`.

`Open ADB Device` connects to the Android device of an ADB driver. It uses
[adbutils](https://github.com/openatx/adbutils) through a port forward. Thus a
local `adb` program is not necessary for an ADB server driver (`AdbServer`, or
the `adb` child of an emulator). For an `AdbDevice` driver, a local `adb`
program is necessary.

```robotframework
Open ADB Device    emulator    alias=phone    timeout=5 min
${model}=    ADB Get Property    ro.product.model
ADB Install    ${CURDIR}/app.apk
${output}=    ADB Shell    pm list packages
[Teardown]    Close All ADB Devices
```

You can open more than one device. The other keywords use the current device.
`Switch ADB Device` changes the current device. A device closes at the end of
its `scope`, when its session closes, or with `Close ADB Device`.

| Keyword | Arguments | Description |
| --- | --- | --- |
| `Open ADB Device` | `path, alias=None, serial=None, timeout=180s, wait_for_boot=True, scope=suite, session=None` | Connects to the Android device of the ADB driver at `path` and makes it the current device. |
| `Switch ADB Device` | `alias` | Makes the device with `alias` (or index) the current device. |
| `Close ADB Device` | `alias=None` | Closes the current device, or the device with `alias`. |
| `Close All ADB Devices` | | Closes all devices. |
| `ADB Shell` | `command, timeout=None, expected_rc=0` | Runs `command` in the shell of the device. Returns the output. |
| `ADB Install` | `apk, replace=True, grant_permissions=True` | Installs the APK file `apk`. |
| `ADB Uninstall` | `package` | Removes `package` from the device. |
| `ADB Push` | `local, remote` | Copies the local file `local` to `remote` on the device. |
| `ADB Pull` | `remote, local=None` | Copies `remote` from the device to `local`. Returns the local path. |
| `ADB Get Property` | `name` | Returns the system property `name`. |
| `ADB Wait For Boot` | `timeout=180s` | Waits until the device completes its startup. |
## Make client resources

`jmp-robot generate` writes a client resource. This `.resource` file imports
`Jumpstarter`, declares a session with `Session`, and imports a `Driver`
library for each driver.

The same input always gives the same file, and the file contains no
credentials. Thus you can commit it.

```console
$ jmp-robot generate                          # every client of robot.toml
$ jmp-robot generate --client rpi4            # one client
$ jmp-robot generate --exporter-config exporter.yaml -o client.resource
$ jmp shell --selector board=rpi4 -- jmp-robot generate --live
```

Without a source on the command line, the generator makes a resource for each
client of the nearest project file.

- If a client has an `exporter-config`, the generator reads the drivers from
  that file. A connection is not necessary.
- If a client has only a `selector` or a `lease`, the generator reads the
  drivers from the exporter. With `--live`, it does this for all clients.
- To read from the exporter, the generator uses the `jmp shell` that it runs
  in. If there is no shell, it gets a lease with the `selector` or `lease` of
  the client.

| Option | Description |
| --- | --- |
| `--project FILE` | The project file. The default is the nearest `robot.toml` or `pyproject.toml` that has client settings. |
| `--client NAME` | Makes the resource of this client only. You can give this option more than once. |
| `--live` | Reads the drivers from the exporter. |
| `--exporter-config CONFIG` | An exporter config, as a path or an alias. |
| `--selector SELECTOR` | Gets a lease with this label selector. |
| `--lease NAME` | Uses this lease. |
| `--config CONFIG` | The client config for the lease: an alias, a path or `env`. |
| `-o`, `--output FILE` | The resource file to write. |
| `--session NAME` | The session name. The default is the client name, or `default`. |
| `--alias PATH=PREFIX` | The keyword prefix for a driver. You can give this option more than once. |
| `--roles` | Makes role libraries for groups of drivers that are the same. |
| `--include GLOB`, `--exclude GLOB` | Includes or excludes the drivers whose path matches. You can give these options more than once. |

You cannot use `--exporter-config`, `--selector` and `--lease` together.

Two drivers can get the same keyword name, because Robot Framework ignores
spaces and underscores. For example, `a_b.c` and `a.b_c` both give `A B C`.
Then the generator fails and gives the names of the drivers. Set an alias for
one of them.

Exit codes: `0` for success, `2` for an incorrect command or configuration.

### The client resource file

```robotframework
*** Settings ***
Documentation    Generated by `jmp-robot generate` from a live exporter (device Rpi4, session rpi4). Do not edit: regenerating overwrites it.
Library    jumpstarter_robot.Jumpstarter    auto_import=False
Library    jumpstarter_robot.Session    rpi4    exporter_config=${JMP_RPI4_EXPORTER_CONFIG}    selector=${JMP_RPI4_SELECTOR}    lease_name=${JMP_RPI4_LEASE_NAME}    config=${JMP_RPI4_CLIENT_CONFIG}    AS    session.rpi4
Library    jumpstarter_robot.Driver    dutlink.power    client=jumpstarter_driver_power.client.PowerClient    prefix=Main Power    session=rpi4    AS    rpi4.dutlink.power

*** Variables ***
${JMP_RPI4_EXPORTER_CONFIG}    ${EMPTY}
${JMP_RPI4_SELECTOR}    board=rpi4
${JMP_RPI4_LEASE_NAME}    ${EMPTY}
${JMP_RPI4_CLIENT_CONFIG}    lab
```

Variables tell the session how to connect. Thus you can use the same resource
with a different exporter:

```console
$ robot -v JMP_RPI4_SELECTOR:board=rpi5 tests/
$ robot -v JMP_RPI4_LEASE_NAME:<lease> tests/
```

- The `default` session uses `${JMP_EXPORTER_CONFIG}`, `${JMP_SELECTOR}`,
  `${JMP_LEASE_NAME}` and `${JMP_CLIENT_CONFIG}`.
- A session with a different name has its own variables, such as
  `${JMP_RPI4_SELECTOR}`. Thus one test file can import the resources of many
  sessions.
- If such a session has no selector, lease name or client config, it uses the
  `default` variables from the command line, such as `-v JMP_SELECTOR`.
- Paths are relative to the resource file (`${CURDIR}/exporter.yaml`).
- With roles, a list variable gives the devices for `Use Device`:
  `@{DEVICES}` for the `default` session and `@{RPI4_DEVICES}` for the session
  `rpi4`.
- The `AS` name of a library is the driver path. For a session that is not
  `default`, the session name comes first.

## Project settings

The generator reads `[tool.jumpstarter.client]` from `robot.toml` or from
`pyproject.toml`. It looks in the current directory first, and then in each
parent directory. In each directory, it uses the first of these:

1. A `robot.toml` that has client settings.
2. A `pyproject.toml` that has client settings.
3. A `robot.toml` without client settings.

```toml
[tool.jumpstarter.client]          # defaults for every client below
config = "lab"                     # client config alias, path or "env"
roles = true

[tool.jumpstarter.client.rpi4]     # one client; its name is also the session name
selector = "board=rpi4"
resource = "client-rpi4.resource"

[tool.jumpstarter.client.rpi4.aliases]   # driver path = keyword prefix
"dutlink.power" = "Main Power"
```

Keys of `[tool.jumpstarter.client]`. These apply to all clients:

| Key | Description |
| --- | --- |
| `config` | The client config: an alias, a path or `env`. |
| `roles` | `true` makes role libraries for groups of drivers that are the same. |
| `include` | A glob, or a list of globs. The generator includes only the driver paths that match. |
| `exclude` | A glob, or a list of globs. The generator excludes the driver paths that match. |

Keys of `[tool.jumpstarter.client.<name>]`:

| Key | Description |
| --- | --- |
| `exporter-config` | An exporter config, as a path or an alias. By default, the resource then uses {term}`local mode`. |
| `selector` | The label selector of the lease. |
| `lease` | The name of an existing lease. |
| `config` | The client config: an alias, a path or `env`. This replaces the default. |
| `resource` | The resource file to write. The default is `client-<name>.resource`. |
| `aliases` | A table of driver path (or role) and keyword prefix. |
| `include`, `exclude`, `roles` | The same as above, for this client only. |

Paths are relative to the project file. A value without a path separator and
without a `.yaml` suffix is an alias.

You cannot use the name of a setting as the name of a client. The generator
refuses keys that look like credentials (`token`, `password`, `secret`). It
writes a warning if a client config file in the project contains a token.

## Change the keywords of a driver

Each public method of a `DriverClient` class is a keyword. You do not change
the driver. To rename, tag or hide a keyword, use the
[`robot.api.deco`](https://robot-framework.readthedocs.io/en/stable/autodoc/robot.api.html)
decorators of Robot Framework on the client class:

| Decorator | Effect |
| --- | --- |
| `@keyword(name=None, tags=(), types=())` | Gives a keyword a name or tags. `name` replaces the words of the method name. The library adds the prefix of the driver. `types` replaces the argument types. `types=None` stops the conversion. |
| `@not_keyword` | Hides a public method from Robot Framework. |
| `@library(auto_keywords=False)` | On the client class: only the methods with `@keyword` become keywords. |

## Completion with RobotCode

[RobotCode](https://robotcode.io/) reads the keywords of each library that a
test file imports. Thus a client resource gives completion and documentation
for each driver keyword. A lease is not necessary.

1. Select the Python interpreter of the environment that has
   `jumpstarter-robot` and the driver packages (**Python: Select
   Interpreter**).
2. Import the client resource in each test file
   (`Resource    client.resource`).
3. Put `paths`, `python-path` and `output-dir` in `robot.toml`, with the
   `[tool.jumpstarter.client]` settings.
4. After you make the resource again, run **RobotCode: Clear Cache and Restart
   Language Servers**.

To run tests from your editor on a board with a lease:

1. Make the lease one time:
   `jmp create lease -l board=rpi4 --duration 4h`.
2. Give the session the same selector. Set `selector` for the client, or set
   `JMP_RPI4_SELECTOR = "board=rpi4"` in the `[variables]` of RobotCode.

Each test run then uses that lease and does not release it. Refer to
[Use an active lease again](#use-an-active-lease-again).

## Limits

- The keywords come from the client classes that are installed. If the client
  of a driver is not installed, the generator ignores that driver. This also
  applies if `drivers.allow` in the client config does not permit the client.
- An exporter config lists only the drivers that it configures. Some drivers
  make their own child drivers. To include these child drivers, use `--live`.
- An `async` client method gets no keyword. Use `Open Driver Context` for a
  context manager. Use `Call Driver` for all other methods.
- `Call Driver` and `Open Driver Context` convert text arguments to the types
  of the client method. `Collect Driver Stream` does not convert arguments.
  Write a number as `${5}`. It returns the values from the driver as
  dictionaries.
- In `jmp shell`, each session uses the exporter of the shell. In a
  `jmp shell` on a lease with members, the sessions are the shell's roles,
  and a session with another name fails.
- The roles of a lease with members are sessions by their own names, so one
  run cannot hold two leases with the same role names, or a role and another
  session of the same name.
- A client resource describes sessions of one exporter. For a lease with
  members, import the `Lease` library and a `Driver` library for the drivers
  of each role yourself.
- To attach to a lease with members by name, declare it with the `Lease`
  library (`lease_name=`) or set `JMP_LEASE` next to a `Lease` import or
  `Acquire Lease    template=...`; `Acquire Lease    lease_name=...` alone
  attaches to a lease of one exporter.
- Inside `jmp shell` on a lease with members, `Get Lost Roles` reports the
  roles that were lost when the shell started.
- Keywords from `auto_import` exist only after the session connects.
  `robot --dryrun` does not connect, and thus it cannot find these keywords.
  Test files that use a client resource operate correctly with `--dryrun`.
- A keyword holds a lock while it communicates with an exporter. Thus keywords
  from different threads run one at a time.
