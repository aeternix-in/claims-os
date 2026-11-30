-- where on the page each value was read: word boxes per page, a box per field (0..1 of the page, top-left origin)
alter table document_pages add column if not exists words jsonb;
alter table extracted_fields add column if not exists bbox jsonb;
