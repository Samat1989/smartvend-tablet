-- Витрина: валюта в get_storefront и честный срок жизни заказа в get_order_status.
--
-- 1. get_storefront отдаёт currency ('KZT' | 'KGS'). Правило то же, что в админке
--    (currencyOf): канал оплаты планшета ODG (O!Dengi) — сомы, всё остальное
--    (в т.ч. машина без планшета, статуса нет) — тенге. Витрина маппит код в знак.
--
-- 2. get_order_status: окно оплаты — 60 с от QR (PAY_WINDOW_MS в rt_payment.ts).
--    На Realtime-пути окно закрывает сама функция (status='expired'), а на
--    MQTT/relay-пути заказ без оплаты оставался 'pending' навсегда, и витрина
--    гадала по своему таймеру. Теперь pending старше 60 с + 15 с на доставку
--    команды открытия читается как 'expired'. Это только ответ чтения: строку
--    не меняем, поэтому поздний complete-order по-прежнему может её закрыть
--    (и тогда статус станет completed/paid).

create or replace function public.get_storefront(p_token text)
returns jsonb
language sql
security definer
set search_path = public
as $$
  select case when m.id is null then null else jsonb_build_object(
    'machid', m.id,
    'name', m.name,
    'kind', m.kind,
    'currency', case
      when exists (
        select 1 from device_status ds
         where ds.machid = m.id and ds.ter_number = 'ODG'
      ) then 'KGS' else 'KZT' end,
    'items', coalesce((
      select jsonb_agg(jsonb_build_object(
        'id', i.id, 'name', i.name, 'price', i.price, 'stock', i.stock,
        'image_url', i.image_url, 'category_id', i.category_id
      ) order by i.name)
      from inventory i where i.micromarket_id = m.id
    ), '[]'::jsonb)
  ) end
  from micromarkets m
  where m.qr_token = p_token;
$$;

revoke all on function public.get_storefront(text) from public;
grant execute on function public.get_storefront(text) to anon, authenticated;

create or replace function public.get_order_status(p_orderid text)
returns text
language sql
security definer
set search_path = public
as $$
  select case
           when po.status = 'completed' then coalesce(
             (select case s.door_status
                       when 'opened'  then 'completed'
                       when 'pending' then 'paid'
                       else 'door_failed'
                     end
                from sales s
               where s.order_id = po.orderid
               limit 1),
             'completed')
           when po.status = 'pending'
                and po.created_at < now() - interval '75 seconds' then 'expired'
           else po.status
         end
    from pending_orders po
   where po.orderid = p_orderid;
$$;

revoke all on function public.get_order_status(text) from public;
grant execute on function public.get_order_status(text) to anon, authenticated;
