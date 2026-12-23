(member_expression object: (this) @qualifier property: (property_identifier) @name)
; `Retry.LIMIT`: a name written as a type's
(member_expression object: (identifier) @qualifier property: (property_identifier) @name)
; `this.car.make`: a field of a field whose type the file says
(member_expression object: (member_expression object: (this) property: (property_identifier)) @qualifier property: (property_identifier) @name)
