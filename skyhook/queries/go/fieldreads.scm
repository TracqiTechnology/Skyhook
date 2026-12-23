; `c.items` in a method of `c`'s type (`func (c *Cart) Count()`): the field is the receiver's.
(selector_expression operand: (identifier) @qualifier field: (field_identifier) @name)
; `g.car.Make`: a field of a field whose type the struct says
(selector_expression operand: (selector_expression operand: (identifier) field: (field_identifier)) @qualifier field: (field_identifier) @name)
