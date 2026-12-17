# After-sales services plan

Draft, 15 Dec 2026. Not built yet: this is the plan and the screen designs only.

## Summary

Services become a second thing the shop sells, booked like an order but delivered by a technician on a chosen day. A customer books a service on its own ("TV mounting"), as an add-on when buying a product ("Mount it for me, +KSh 2,500"), or from a delivered order ("Get it installed" or "Request a repair").

There are two kinds of service:

- **Fixed price** (mounting, installation, setup): the price is known up front, like a product.
- **Quote after inspection** (repairs): the customer pays a small call-out fee, the technician checks the item and sends a quote, and the customer accepts or declines it on their phone.

The technician gets a private job link by SMS, the same way riders do today, and finishes the job with the customer's 4-digit PIN. Most of the building blocks already exist in the shop: delivery zones, M-Pesa, wallet, cash on delivery, the rider link and PIN, SMS through the outbox, and the returns flow.

The screens for this plan are in [designs/](designs/) (open the HTML files in a browser): services page, booking, repair tracking with a quote, the technician's job link, and the admin bookings list and booking detail.

## Finding and booking a service

Customers reach services from four places, and all four open the same booking form.

| Where | What the customer sees | What is filled in for them |
| --- | --- | --- |
| Services page (menu and home page tile) | A list of services with price or "from" price | Nothing |
| Product page of a linked product (e.g. TVs) | A tick box "Mount it for me, +KSh X" under Add to cart | The service, linked to the order |
| Cart and checkout | The same add-on, if the item is in the cart | The service, linked to the order |
| My orders, on a delivered order | "Get it installed" and "Request a repair" buttons | The service, the item and the address |

The booking form has four short steps on one phone screen:

1. **What:** the service, and for repairs the item (brand, model, what's wrong, up to 4 photos).
2. **Where:** a saved address or a new one with landmark and map pin, from the same address picker as checkout. Only areas marked "technicians cover this area" can be picked; others see "Ask on WhatsApp".
3. **When:** a day in the next 14 days and a time window (morning 8 to 12, afternoon 12 to 4, evening 4 to 7). Full windows are greyed out.
4. **Pay:** the amount due now and the method (next section), then "Book".

A service added at checkout is booked automatically for the day after delivery. The customer can change the day from the order page. Guests (PR #63) can book with a name and phone number, the same as guest checkout.

## Pricing

Each service has one pricing type, set by staff. The prices below are examples only, to show the shape; brayo sets the real ones.

| Pricing type | Used for | What the customer pays | Example |
| --- | --- | --- | --- |
| Fixed | Mounting, installation, setup | The listed price, which can vary by size (variants, as products have) | TV mounting up to 43": KSh 2,000; 50" to 65": KSh 3,000 |
| Quote after inspection | Repairs | A call-out fee up front, then the quote if they accept it. The call-out fee counts toward the repair | Call-out KSh 500, then a quote such as KSh 3,800 |

- **Travel:** each delivery zone gets an optional "technician travel fee", added to the booking, the same way zones add a delivery fee today. Default KSh 0 for nearby zones.
- **Parts:** a repair quote lists labour and parts as separate lines, so the customer sees what they pay for.
- **Wall bracket:** sold as a normal product. The mounting booking asks "Do you have a bracket?" and offers to add one.
- **Promo codes and Pamoja deals:** not applied to services at first.

## Payment

Services use the payment methods the shop already has, with one rule: something is paid up front only when a no-show would cost the shop.

| Booking | Paid when booking | Paid at the end of the job |
| --- | --- | --- |
| Fixed price, booked alone | Nothing (or full price by M-Pesa or wallet, if the customer prefers) | The rest, by M-Pesa prompt or cash to the technician |
| Fixed price, added to an order | Paid with the order, whatever method the order uses | Nothing, or cash if the order was cash on delivery |
| Repair | Call-out fee by M-Pesa or wallet | The accepted quote minus the call-out fee, by M-Pesa prompt or cash |

- **M-Pesa at the end:** the technician's job page has a "Send M-Pesa prompt" button that pushes the STK request to the customer's phone, so technicians handle less cash.
- **Cash:** the job page shows "Collect KSh X", like the rider page. Staff confirm cash received, as for cash on delivery.
- **Wallet:** usable for anything paid up front. Cancelled bookings refund to the wallet by default, as cancelled orders do.
- **Guests:** M-Pesa and cash only, no wallet, matching guest checkout.
- **Money records:** services keep the same two separate statuses as orders (what is happening, and whether the money is in), and payments go in the existing payments table so reports and refunds keep working.

## Scheduling and technicians

Technicians work without a shop account, through a private job link, just as riders do today.

- **Technicians list:** staff add each technician once (name, phone, which services they do, which areas they cover, active or not). They are not staff logins, so nobody new can open the admin panel.
- **Capacity:** shop settings hold how many jobs fit in each time window per day (default 3). A window shows as full on the booking form once it reaches that number.
- **Confirming:** a new booking lands as "Requested". Staff pick a technician who does that service in that area, keep or change the time, and press Confirm. The customer gets an SMS with the day, window, technician's first name and their job PIN.
- **Job link:** confirming sends the technician an SMS (and a WhatsApp button for staff) with a link to the job page: customer name and phone, address with landmark and "Open in Google Maps", the item and photos, and the amount to collect. The link works only for the current technician and stops working if the job is reassigned, like the rider link stops when a new PIN is made.
- **On the job page** the technician taps, in order: On my way, Arrived, (for repairs) Send quote, Done. Done asks for the customer's 4-digit PIN and up to 4 photos of the finished work, the same way packing proofs work.
- **Same trip as delivery:** when a mounting is added to an order and the rider can also mount, staff can give the same person both links. That stays a staff choice, not a separate flow.

## Statuses, tracking and SMS

Every booking ends at Done; repairs pass through a quote first.

```mermaid
flowchart LR
  Requested --> Confirmed --> OnTheWay[On the way] --> Arrived
  Arrived -- fixed price --> Done["Done (PIN)"]
  Arrived -- repair --> Quote[Quote sent]
  Quote -- accepted --> Done
  Quote -- declined --> Declined[Quote declined]
  Requested -- cancelled before the job --> Cancelled
```

The customer follows the booking on a page shaped like today's order tracker. The money side has its own status (not paid, call-out paid, paid, refund due, refunded), as orders do.

| When | SMS to the customer | SMS to the technician |
| --- | --- | --- |
| Booked | We have your booking for \[day, window\]; we'll confirm soon | None |
| Confirmed | \[Technician\] comes on \[day, window\]. Your job PIN is 4821. Give it only when the work is done | Job link |
| On the way | \[Technician\] is on the way, call \[phone\] | None |
| Quote sent | Your repair quote is KSh X. Accept or decline: \[link\] | Customer accepted or declined |
| Done | Job done, receipt: \[link\]. 30-day guarantee. Rate the job: \[link\] | None |
| Moved or cancelled | New time, or refund details | Job moved or cancelled |

## Admin screens and roles

Four new admin pages sit under a new "Services" group in the admin sidebar.

| Page | What staff do there | Who can open it |
| --- | --- | --- |
| Bookings | Today's and upcoming jobs, filtered by status, day and technician; a "Needs you" count for new requests and quotes to check | Owner, manager |
| Booking detail | Confirm or move the time, assign or change the technician, see the timeline and photos, record cash, resend links, cancel | Owner, manager (refunds owner only) |
| Services | Add and edit services: name, photo, pricing type, price or call-out fee, size options, which products show the add-on | Owner, manager |
| Technicians | Add technicians, their services and areas, and turn them on or off | Owner |

- **Packers** don't see services, since packing doesn't touch them.
- **Dashboard:** adds a "Jobs today" card and service income in the sales report, split from product sales.
- **Order page:** an order with a service shows it as a line with a link to the booking.

## Cancelling, warranty and problems after the job

- **Customer cancels or moves:** free until the evening before the booked day, from the booking page. After that, or once the technician is on the way, the call-out fee is kept. Money goes back to the wallet by default, or to M-Pesa if the customer asks (owner sends it, as with refunds today).
- **Technician no-show or shop cancels:** the customer gets everything back and an SMS with a link to pick a new time.
- **Quote declined:** the job closes as "Quote declined". The call-out fee is kept, since the technician did come and check the item.
- **Workmanship guarantee:** 30 days from Done (a shop setting, like the 7-day return window). Within it, the booking page shows "Report a problem": what's wrong and photos. Staff then book a free revisit. This reuses the shape of the returns flow.
- **Parts:** a repair quote can state a parts warranty (for example 3 months), shown on the receipt.
- **Reviews:** after Done, the SMS asks for a 1 to 5 star rating of the job, shown to staff per technician. Public service reviews can come later.

## What it reuses and the build order

Most of this sits on parts the shop already has, so the new code is mainly three tables and the pages around them.

| Already in the shop | Reused for |
| --- | --- |
| Delivery PIN and rider link (delivery.py) | Job PIN and technician job link |
| Order status and payment status kept apart (statuses.py) | Booking status and booking payment status |
| M-Pesa STK push, wallet, cash on delivery, payments table | Call-out fee, final payment, refunds |
| Delivery zones and saved addresses with map pin | Service areas, travel fee, job address |
| Outbox SMS (Africa's Talking) and order emails | Booking SMS and emails |
| Packing proof uploads | Job photos and repair photos |
| Returns flow | Report a problem and revisit |
| Roles: owner, manager, packer | Who sees the Services pages |
| Guest checkout (PR #63) | Guest bookings |

New tables: `services` (the catalogue, with size options), `technicians`, and `service_bookings` with its event history and quote lines.

Suggested order of work, each a small release:

1. Services catalogue, the Services page and standalone booking for fixed-price jobs, with staff confirming by hand.
2. Technician list, job link with PIN, and SMS at each step.
3. Repairs: call-out fee, quotes, accept or decline.
4. Add-on on product pages and checkout, and buttons on delivered orders.
5. Guarantee, problem reports and ratings.

## Open questions and the defaults chosen

Four answers only brayo can give shape the first release:

- [ ] Which services at launch, and their prices (and call-out fee for repairs)?
- [ ] Own technicians, partner fundis paid per job, or both? How many to start?
- [ ] Which areas can technicians reach?
- [ ] Repairs only for items bought from ESA E-Shop, or any item?

Every other choice above is a default that can change:

| Choice | Default |
| --- | --- |
| Ways in | Services page, product add-on, checkout add-on, delivered-order buttons |
| Pricing types | Fixed, and quote after inspection with a call-out fee |
| Paid up front | Repairs: call-out fee. Fixed jobs: nothing, unless added to an order |
| Paying at the end | M-Pesa prompt from the technician's page, or cash |
| Time windows | Morning 8 to 12, afternoon 12 to 4, evening 4 to 7, up to 14 days ahead |
| Jobs per window | 3 per day |
| Technician access | Private job link, no account |
| Finishing a job | Customer's 4-digit PIN plus photos |
| Free cancellation | Until the evening before |
| Refunds | To the wallet; M-Pesa on request, sent by the owner |
| Guarantee | 30 days on workmanship |
| Admin access | Owner and manager; technicians list owner only; packers none |
| Guests | Can book with name and phone; no wallet |
