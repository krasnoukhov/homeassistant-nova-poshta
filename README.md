# Home Assistant Nova Poshta integration

The Nova Poshta integration allows you to track delivered parcels, exposed as sensor per warehouse.

## Highlights

### Track delivered parcels

- Supports multiple warehouses (post office, poshtomat, different cities)
- Separate integration for every person in the household
- Settlements are spelled the official Ukrainian way (KMU 2010), so a parcel at
  Івано-Франківськ №26 is **Delivered parcels in Ivano-Frankivsk@26**. Sensors made before
  1.10.0 with the older spelling (`Ivano-Frankivs'k`) keep their entity id and history.

### Track parcels on the way

More sensors count what isn't done yet:

- **Incoming parcels in transit**: parcels heading to you, from the moment the sender
  hands them over until they reach the warehouse. Limited to the tracked settlements.
- **Incoming parcels elsewhere**: only when you track some settlements (see below). Parcels
  heading to you in any other settlement, on the way or already waiting there, so a parcel
  sent to the wrong city shows up in time to redirect it. Once a redirect is ordered
  (status 104) it drops out, and the new waybill counts wherever it now goes.
- **Sent parcels not received**: parcels sent from your phone number that the recipient
  hasn't picked up yet, including the ones waiting at their warehouse. A parcel shows up
  as soon as its waybill is created in your account, before you hand it over.
- **Parcels to send**: waybills created in your account whose parcel you haven't handed
  over yet. Waybills made for you elsewhere, for example by a marketplace, show up only
  once the parcel is handed over, so they never count here. A waybill that's never sent
  drops out after 30 days.

Besides `parcels`, every sensor has a `details` attribute with one entry per parcel:
`number`, `status`, `status_code`, `status_updated`, `description`, `sender`, `recipient`,
`from`, `to`, `warehouse`, `created`, `expected`, `received`, `paid_storage_from`,
`returns_on`, `declared_value`, `delivery_cost`, `delivery_payer`, `delivery_to_pay` and
`cash_on_delivery`. `delivery_to_pay` is the delivery cost while Nova Poshta still waits
for you to pay it, and empty once it's paid or someone else pays.
These sensors also have `next_expected`, the earliest expected delivery. Dates
are Kyiv times with their offset, so templates can compare them with `now()`.

A parcel whose address changed (status 104) because you ordered a redirect from this
account in the last 30 days also has a `redirect`: the `order` number, the new settlement
(`to`), its `kind` (`parcel locker`, `branch` for any other numbered warehouse, or
`address`), the `warehouse` number and the `expected` date. Until Nova Poshta makes the
waybill for the new leg, the parcel itself still shows its old destination. Redirects
ordered elsewhere, for example by the sender, aren't listed.

A redirect or a return gets a new waybill, at whatever point of the trip it was ordered.
The new waybill's `previous_waybill` gives the `number` it continues, the `reason` as
Nova Poshta names it (`Redirecting` for a redirect), and, from the first waybill of the
trip (`first_number`), the `sender`, where it came `from` and when it was `created`.

Parcels that aren't received yet also have a `timeline`, the same one the Nova Post app
shows: every stop passed, the current one and the planned ones, each with its `state`
(`passed`, `now` or `future`), `event`, `description`, `time` and `side` (`sender` or
`recipient`, the end of the trip the stop is at). `place` is for the name of the depot or
sorting centre, which Nova Poshta leaves empty for now.

Nova Poshta's API speaks Ukrainian only. Turn on **Show in English** (at setup, or later
under **Configure**) to get `status`, the timeline's `description` and the `from` and `to`
settlements in English (the settlements in Nova Poshta's own Latin spelling). It starts on
for a new entry when Home Assistant isn't set to Ukrainian, and stays off for entries made
before it existed, so their attribute values don't change. What people typed
themselves, like the parcel's `description` and the sender's name, stays as it is. A status
or event with no English yet falls back to Nova Poshta's own text. The English follows the
Nova Post app: a warehouse is a "branch" there and a poshtomat a "parcel locker".

While Nova Poshta doesn't answer, the sensors keep their last known parcels for up to a
day, also through a restart of Home Assistant; after that they become unavailable. The
**Last update** sensor has the time of its last answer.

### React to status changes

Whenever a parcel changes status, the `nova_poshta_parcel_status` event fires with the same
fields as `details` except the `timeline`, plus `direction` (`incoming` or `sent`),
`previous_status_code` and `entry_id`. `direction` is where the parcel is going: the return
of a parcel you refused is `sent`, though Nova Poshta lists it among your incoming ones.
Events fire for parcels in every settlement, not only the tracked ones:

```yml
alias: Parcel arrived
trigger:
  - platform: event
    event_type: nova_poshta_parcel_status
    event_data:
      direction: incoming
condition:
  - condition: template
    value_template: "{{ trigger.event.data.status_code in ['7', '8'] }}"
action:
  - service: notify.notify
    data:
      title: "{{ trigger.event.data.description }}"
      message: "{{ trigger.event.data.status }}, {{ trigger.event.data.to }} @{{ trigger.event.data.warehouse }}"
mode: queued
```

### Send a parcel

Two actions create and delete waybills from your account, between branches or
parcel lockers given by number. Only administrators can run them, unless
**Let non-admins send parcels** is ticked in the integration's options. Even
then, non-admins can cancel only the waybills sent from Home Assistant, not
the ones made in the Nova Poshta app.

- **Send a parcel** (`nova_poshta.send_parcel`) takes the two cities (in
  Ukrainian) and branch or parcel locker numbers, the recipient's name (surname
  first) and phone (`380XXXXXXXXX` or `0XXXXXXXXX`), the weight, the declared
  value, the contents and who pays. Where several places share a name, add the
  region after a comma: `Іванівка, Харківська`.
  Optionally Nova Poshta packs it for you, at a branch, in one of their envelopes
  or boxes.
  It answers with the waybill `number`, the delivery `cost`, the `expected` date,
  the `recipient` name used and whether it was saved as a `new_contact`, and
  where it goes `from` and `to` as Nova Poshta resolved them: check those
  before you hand the parcel over.
- **Cancel a waybill** (`nova_poshta.cancel_waybill`) deletes one by number.

Nothing is charged until you hand the parcel over, and until then you can cancel
the waybill. The new waybill shows up in **Sent parcels not received** at once.

A script with fields gives you a form on a dashboard:

```yml
alias: Send a parcel
fields:
  to_city: {name: To city, required: true, selector: {text: {}}}
  to_branch: {name: To branch or parcel locker, required: true, selector: {text: {}}}
  recipient_name: {name: Recipient, required: true, selector: {text: {}}}
  recipient_phone: {name: Phone, required: true, selector: {text: {type: tel}}}
  description: {name: Contents, required: true, selector: {text: {}}}
sequence:
  - action: nova_poshta.send_parcel
    data:
      from_city: Київ
      from_branch: "1"
      to_city: "{{ to_city }}"
      to_branch: "{{ to_branch }}"
      recipient_name: "{{ recipient_name }}"
      recipient_phone: "{{ recipient_phone }}"
      weight: 1
      declared_value: 200
      description: "{{ description }}"
    response_variable: waybill
  - action: persistent_notification.create
    data:
      title: Waybill {{ waybill.number }}
      message: "{{ waybill.cost }} UAH, expected {{ waybill.expected }}"
```

Courier pickup, address delivery and cash on delivery aren't supported.

### Redirect a parcel

**Redirect a parcel** (`nova_poshta.redirect_parcel`) orders a redirect of a parcel coming
to you to another branch or parcel locker, as the Nova Post app does. Give its `number`,
the city (`to_city`, in Ukrainian, as for sending) and the branch or parcel locker number
(`to_branch`). You pay for the redirect at pickup. Like sending, it's for administrators
only, unless **Let non-admins send parcels** is ticked.

Nova Poshta checks first whether the parcel can be redirected. The action answers with a
`result`:

- `ordered`: the redirect is ordered, and `order` is its number. The parcel gets status
  104 (address changed), and once Nova Poshta makes the new waybill it shows where it now
  goes.
- `already`: the parcel already goes to that branch, and nothing is ordered.
- `not_allowed`: Nova Poshta doesn't allow a redirect now, and `reason` says why when it
  does.
- `refused`: Nova Poshta turned the order down, for example a parcel too big for the
  locker, and `reason` has its text.

`to` is where the redirect goes, as Nova Poshta resolved it. Without a response variable,
`not_allowed` and `refused` are errors. Redirects to a home address aren't supported.

A push about a parcel in **Incoming parcels elsewhere** can offer it as a button, with
`actions: [{action: "REDIRECT_{{ number }}", title: "Redirect home"}]` in its `data`.
The automation that answers the button:

```yml
triggers:
  - trigger: event
    event_type: mobile_app_notification_action
conditions:
  - "{{ trigger.event.data.action.startswith('REDIRECT_') }}"
actions:
  - action: nova_poshta.redirect_parcel
    data:
      number: "{{ trigger.event.data.action[9:] }}"
      to_city: Київ
      to_branch: "222"
    response_variable: redirect
  - action: notify.mobile_app_phone
    data:
      message: "{{ redirect.result }} {{ redirect.reason or '' }}"
```

### Track a parcel by number

Nova Poshta's lists only show you an incoming parcel once the sender has handed it over.
Before that, a waybill the sender has created is invisible to the integration, though the
Nova Post app shows it. **Track a parcel** (`nova_poshta.track_parcel`) follows one by its
number: it joins the incoming parcels in transit at once, with its status, contents, sender
and destination, and is followed through public tracking until the lists have it, or it's
received or deleted. Until then it shows whatever its settlement, and adds no warehouse
sensor, so a parcel tracked for someone else's phone isn't counted as delivered to you. **Stop tracking a parcel** (`nova_poshta.stop_tracking_parcel`) ends
that early. The numbers followed are kept across restarts. Such a parcel also has
`warehouse_kind` (`branch` or `parcel locker`), since no stop of its timeline says yet.

### Track only some settlements

Using one account in several homes? Pick the settlements each Home Assistant tracks, at setup
or later under **Configure**. Warehouses elsewhere get no sensors, and existing sensors for them
are deleted. Parcels heading anywhere else show in **Incoming parcels elsewhere**. The list
offers settlements your parcels went to; to add another, type its name in
Ukrainian (e.g. `Київ`). Pick none to track everything.

<img src="https://github.com/krasnoukhov/homeassistant-nova-poshta/assets/944286/9d41505b-087b-49b1-ad63-c84401096459" alt="sensors" width="400">
<br>
<img src="https://github.com/krasnoukhov/homeassistant-nova-poshta/assets/944286/c88a9f39-d2a3-441e-a501-c0223a0cc9b5" alt="sensors" width="400">

### Use the UI to set up integration

<img src="https://github.com/krasnoukhov/homeassistant-nova-poshta/assets/944286/ff42b312-6758-4c40-80b3-eed8cdda9596" alt="setup" width="400">

An API key works for a year. When Nova Poshta stops accepting it, a repair says so and the
sensors keep the last known parcels. Extend the key by a year in the
[business cabinet](https://new.novaposhta.ua/dashboard/settings/developers): the integration
keeps trying and picks it up within 5 minutes. To switch to a new key instead, choose
**Reconfigure** on the entry.

## Example automation

Here's what I use to get a notification when there's a parcel in poshtomat and I'm approaching home:

```yml
alias: Poshtomat
trigger:
  - platform: zone
    entity_id: person.krasnoukhov
    zone: zone.home
    event: enter
condition:
  - condition: numeric_state
    entity_id: sensor.dmytro_delivered_parcels_in_kyiv_XXXX
    above: 0
action:
  - alias: Send critical mobile app notification
    service: notify.mobile_app_dmytro_iphone
    data:
      data:
        push:
          sound:
            critical: 1
            name: default
        url: https://novapost.com/mobileapp/
      title: >
        Посилки в поштоматі: {{ states("sensor.dmytro_delivered_parcels_in_kyiv_XXXX") }}шт
      message: >
        {{ state_attr("sensor.dmytro_delivered_parcels_in_kyiv_XXXX", "parcels") | join("\n") }}
mode: single
```

The `url` is what makes the notification open the Nova Post app when tapped on iOS. It has
to be an `https://` universal link: the companion app doesn't hand custom schemes off to
iOS, so `novapost://` silently does nothing
([home-assistant/iOS#4822](https://github.com/home-assistant/iOS/issues/4822)).
`https://novapost.com/mobileapp/` is claimed by the app's
[association file](https://novapost.com/.well-known/apple-app-site-association), so iOS
hands it to the app rather than opening the web page.

This also depends on the companion app's **Open links in** setting being Safari — with the
in-app browser, the link stays inside Home Assistant and the app never opens.

## Installation

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=krasnoukhov&repository=homeassistant-nova-poshta&category=Integration)

* Search for "Nova Poshta" on HACS tab in Home Assistant
* Click on three dots and use the "Download" option
* Follow the steps
* Restart Home Assistant

## Development

```sh
uv run pytest
uv run ruff format
uv run ruff check --fix
```
