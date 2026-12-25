-- Undo 132. Only for a database that belongs to no bank, or once CELL_BANK is off: an API that has it needs ops.cell.
DROP TRIGGER one_bank_only ON institution.institution;
DROP FUNCTION ops.one_bank_only();
DROP TABLE ops.cell;
