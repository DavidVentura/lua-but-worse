"""Stores to locals and globals, reads and writes of tables' slots and elements, building constructors' tables,
setmetatable and add()."""
from typing import Iterable, Optional, Sequence

from . import ir, access
from .c import KindChecks, Type as CType
from .lattice import BOOL, FALSE, NIL, NONE, TAB, TRUE, only
from .resolve import Binding, GlobalRef, UpvalueRef
from .ownership import Ownership
from .flow_facts import operation_key
from .idioms import DataRun
from .representation import Repr
from .writes import AppendForm, ElementStore, ElementsSet, GenericWrite, NamedWrite, StoreForm, append_form, \
    counted_values, index_write, written_elements
from .slots import Handle, Holds, Kept, Layout, Placement, Repr as SlotRepr, SlotKind, read_elements
from .fieldcode import ElementKey, Form, Guard, Reach, WriteForm
from .tabledata import Dictionary, Item, Positional, Run, Shaped, StringConstant, TableData, TableRef, encode
from .render_arguments import Arguments
from .render_base import shape_handle, Proof, CExpression, Emitted, FoldedPiece, Member, Taken, present_members, \
    CONSTANT_DATA_LEAST


class Tables(Arguments):
    def append_string(self, op: ir.Store[ir.Lowered]) -> None:
        if self.releases.stores[self.position] == StoreForm.SKIPPED:
            return
        _, name = self.binding_c(op.binding)
        for part in self.idioms.appends[operation_key(op)]:
            if part in self.idioms.chr_bytes:
                self.emit(f"rt_builder_byte(&{name}, (uint8_t)({self.code_c(self.idioms.chr_bytes[part])} >> 16));")
            else:
                self.emit(f"rt_builder_append(&{name}, {self.value_c(part)});")

    def code_c(self, code: ir.Value) -> str:
        if code not in self.bundles:
            return self.number_c(code)
        item = self.items(code)[0]
        return item.c if item.repr == Repr.NUMBER else f"{item.c}.num.bits"

    def store(self, binding: Binding | ir.Cell, value: ir.Value, fresh: bool) -> None:
        from .codegen import CodegenError
        form = self.releases.stores[self.position]
        match form:
            case StoreForm.SKIPPED:
                # nothing reads the local again
                return
            case StoreForm.UPVALUE:
                assert isinstance(binding, UpvalueRef)
                assert binding.var.boxed, f"assignment to unboxed upvalue {binding.var.name}"
                self.emit(f"rt_store(&self->up[{binding.index}].box->v, {self.value_c(value)});")
                return
            case StoreForm.ENV:
                raise CodegenError("assigning the global _ENV isn't supported; declare a local _ENV instead", 0)
            case StoreForm.GLOBAL_SCALAR | StoreForm.GLOBAL:
                assert isinstance(binding, GlobalRef)
                target = f"G[{self.cart.global_index(binding.name)}]"
                if form == StoreForm.GLOBAL:
                    self.store_slot(target, value)
                    return
                # it never holds a reference, so neither the old value nor the new one is counted
                self.emit(f"{target} = {self.value_c(value)};")
                return
        assert self.is_local_binding(binding)
        _, name = self.binding_c(binding)
        match form:
            case StoreForm.NUM:
                self.emit(f"{name} = {self.number_c(value)};")
            case StoreForm.SCALAR:
                self.emit(f"{name} = {self.value_c(value)};")
            case StoreForm.ELEMENT:
                self.element_values[binding] = value
            case StoreForm.BUILDER:
                self.emit(f"rt_builder_set(&{name}, {self.value_c(value)});")
            case StoreForm.BOX if fresh:
                self.emit(f"if ({name}) rt_box_decref({name});")
                self.emit(f"{name} = rt_box_new({self.value_c(value)});")
            case StoreForm.BOX:
                self.emit(f"rt_store(&{name}->v, {self.value_c(value)});")
            # a local nothing live is in was released where it died
            case StoreForm.EMPTY_SLOT:
                self.store_slot(name, value, empty=True)
            case StoreForm.SLOT:
                self.store_slot(name, value)

    def store_slot(self, target: str, value: ir.Value, empty: bool = False) -> None:
        taken = self.take(value)
        if taken is not None:
            # the value dies here, so its reference moves instead of being copied
            if empty:
                self.fill(target, taken.c)
            else:
                self.emit(f"rt_move(&{target}, {taken.c});")
            self.give_up(taken)
            return
        if empty:
            self.fill_copy(target, self.value_c(value), self.owners.values[value])
            return
        ownership = self.owners.values[value]
        helper = "rt_move" if ownership in (Ownership.SCALAR, Ownership.IMMORTAL_REFERENCE) else \
            "rt_store_ref" if ownership == Ownership.COUNTED_REFERENCE else "rt_store"
        self.emit(f"{helper}(&{target}, {self.value_c(value)});")

    def load_index(self, result: ir.Value, owner: ir.Value, key: ir.Value, mode: ir.IndexMode) -> None:
        o, k = self.value_c(owner), self.value_c(key)
        if mode == ir.IndexMode.RAW:
            self.define_owned(result, f"rt_std_rawget({o}, {k})")
            return
        named = self.named_read(owner, self.flow.constants.get(key))
        if named is not None:
            assert (named.form == Form.NUMBER) == self.reprs.is_number(result), "a read of the form it was planned"
            self.define(result, CExpression(named.code))
            return
        if not self.is_num(key):
            self.define(result, CExpression(f"rt_get({o}, {k})"))
            return
        kind = self.read_elements(owner)
        if kind is None:
            self.define(result, CExpression(f"rt_get_num({o}, {self.number_c(key)})"))
            return
        reach = Reach.WITHIN if result in self.flow.found_elements else Reach.TESTED
        read = self.cart.fields.element_read(o, self.flow.shape(owner).sites, kind, self.guard(owner), reach,
                                             self.element_key(key))
        assert (read.form == Form.NUMBER) == self.reprs.is_number(result), "a read of the form it was planned"
        self.define(result, CExpression(read.code))

    def element_key(self, key: ir.Value) -> ElementKey:
        constant = self.flow.constants.get(key)
        integer = constant >> 16 if type(constant) is int and constant & 0xFFFF == 0 and 0 < constant < 1 << 31 \
            else None
        return ElementKey(self.number_c(key), integer)

    def read_elements(self, owner: ir.Value) -> Optional[Kept]:
        return read_elements(self.flow.shape(owner), self.flow.get(owner), self.cart.elements_of)

    def set_index(self, owner: ir.Value, key: ir.Value, value: ir.Value, reach: Reach) -> None:
        match index_write(owner, key, reach, self.flow, self.is_num, self.writes):
            case NamedWrite(planned, form):
                self.named_write(owner, value, planned, form)
            case ElementStore(kept):
                self.element_write(owner, key, value, kept)
            case GenericWrite.ANY_KEY:
                self.emit(f"rt_setindex({self.value_c(owner)}, {self.value_c(key)}, {self.value_c(value)});")
            case GenericWrite.NUMBER_KEY:
                self.emit(f"rt_set_num({self.value_c(owner)}, {self.number_c(key)}, {self.value_c(value)});")
            case ElementsSet(kept):
                o, k = self.value_c(owner), self.number_c(key)
                if self.cart.kind_checks == KindChecks.CHECKED:
                    self.emit(f"rt_check_elements({o}, {kept.kind.c});")
                match kept.kind:
                    case SlotKind.BOXED:
                        self.emit(f"rt_set_element_boxed({o}, {k}, {self.value_c(value)});")
                    case SlotKind.NUMBER:
                        self.emit(f"rt_set_element_number({o}, {k}, {self.stored_number(value)});")
                    case SlotKind.TRUTH:
                        self.emit(f"rt_set_element_truth({o}, {k}, {self.value_c(value)});")
                    case handle:
                        assert handle.facts.repr == SlotRepr.HANDLE, handle
                        self.emit(f"rt_set_element_handle({o}, {k}, {handle.c}, {self.value_c(value)});")

    def element_write(self, owner: ir.Value, key: ir.Value, value: ir.Value, kept: Kept) -> None:
        """Writes over an element proven there, where the array keeps what it replaces without a reference or as a
        value: the store itself, as nothing asks __newindex of a present key."""
        guard = self.guard(owner)
        kind = kept.kind
        table = self.cart.fields.element_table(self.value_c(owner), self.flow.shape(owner).sites, kept, guard,
                                               Reach.WITHIN, self.element_key(key))
        index = self.element_key(key).index()
        element = f"RT_ELEMENT({table}, {kind.facts.repr.c_type}, {index})"
        match kind:
            # a number array releases nothing, and a number is never nil
            case SlotKind.NUMBER:
                self.emit(f"{element} = {self.stored_number(value)};")
            case SlotKind.BOXED:
                self.store_slot(element, value)
            case SlotKind.TRUTH:
                proof, c = self.proof(kept, value)
                assert proof != Proof.ABSENT, "a nil written over an element proven there"
                self.emit(f"{element} = {c if proof == Proof.PRESENT else f'rt_shape_truth({c})'};")
            case _:
                proof, c = self.proof(kept, value)
                assert proof != Proof.ABSENT, "a nil written over an element proven there"
                self.emit(f"{element} = {c if proof == Proof.PRESENT else shape_handle(kept, c)};")

    def named_write(self, owner: ir.Value, value: ir.Value, planned: access.Write, form: WriteForm) -> None:
        """Writes by a constant string key into slots, when the tables are all known and each has a slot for it."""
        name, shapes = planned.key, self.flow.shape(owner)
        o = self.value_c(owner)
        guard = Guard.NONE if self.guard(owner) == Guard.NONE else Guard.ERROR
        slot = self.cart.fields.slot(o, shapes.sites, name, planned.placement, guard)

        def put() -> None:
            # a value nothing reads after gives the table its reference rather than lending it one to copy
            taken = self.take(value)
            if taken is None:
                self.emit(f"rt_put({o}, {slot.place}, {self.cart.const_str(name)}, {self.value_c(value)});")
                return
            self.emit(f"rt_put_owned({o}, {slot.place}, {self.cart.const_str(name)}, {taken.c});")
            self.give_up(taken)

        offset, bit = slot.offset, slot.bit
        match form:
            case WriteForm.PLACE_NUMBER:
                self.emit(f"rt_place_set_number(&TV, {o}, {slot.place}, {self.stored_number(value)});")
                return
            case WriteForm.PLACE_PUT:
                put()
                return
            case WriteForm.PUT:
                if self.cart.kind_checks == KindChecks.CHECKED:
                    self.emit(f"(void){slot.values};")
                put()
                return
        kept = slot.kind
        assert kept is not None, "a slot of one layout keeps its key as one kind"
        match form:
            case WriteForm.NUMBER:
                self.emit(f"rt_put_number({slot.values}, {offset}, {self.stored_number(value)});")
            case WriteForm.MAYBE_NUMBER:
                proof, c = self.proof(kept, value)
                if proof == Proof.PRESENT:
                    self.emit(f"rt_put_maybe_bits({slot.values}, {offset}, {bit}, {c});")
                else:
                    self.emit(f"rt_put_maybe_number({slot.values}, {offset}, {bit}, {self.value_c(value)});")
            case WriteForm.TRUTH:
                proof, c = self.proof(kept, value)
                stored = c if proof == Proof.PRESENT else "0" if proof == Proof.ABSENT else f"rt_shape_truth({self.value_c(value)})"
                self.emit(f"rt_put_truth({slot.values}, {offset}, {stored});")
            case WriteForm.HANDLE:
                proof, c = self.proof(kept, value)
                stored = c if proof == Proof.PRESENT else "0" if proof == Proof.ABSENT \
                    else shape_handle(kept, self.value_c(value))
                self.emit(f"rt_put_handle({slot.values}, {offset}, {stored});")

    def proof(self, kept: Kept, value: Member) -> tuple[Proof, str]:
        """How a value goes into an unboxed slot or element kept so: its stored form when the compiler proved it
        has that kind, or the value itself for the runtime to convert."""
        e, t = self.emitted(value), self.type_of(value)
        if t == NIL:
            return Proof.ABSENT, ""
        kind = kept.kind
        match kind:
            case SlotKind.NUMBER | SlotKind.MAYBE_NUMBER if self.is_num(value):
                return Proof.PRESENT, self.number_c(value)
            case SlotKind.TRUTH if e.repr == Repr.BOOLEAN:
                return Proof.PRESENT, f"(uint8_t)(({e.c}) ? 2 : 1)"
            case SlotKind.TRUTH if t in (TRUE, FALSE):
                return Proof.PRESENT, "2" if t == TRUE else "1"
            case SlotKind.TRUTH if only(t, BOOL):
                return Proof.PRESENT, f"(uint8_t)({self.value_c(value)}.b + 1)"
            # a table built in a frame's storage never reaches a handle slot (codegen.frame_built), so a table
            # here is the heap's and its handle is its index; the slot holds what its values can be, so one of
            # them counts references as the slot says, which a checking build has the runtime verify
            case _ if kind.facts.handle is not None and only(t, kind.facts.handle.bit) \
                    and (kept.holds == Holds.TAG_SAYS or self.cart.kind_checks != KindChecks.CHECKED):
                return Proof.PRESENT, f"(uint16_t)({self.value_c(value)}.idx + 1)"
        return Proof.UNPROVEN, self.value_c(value)

    def store_unboxed(self, values_c: str, place: Placement, value: Member) -> Proof:
        """Writes a value into an unboxed slot or element, nil as 0, but for a maybe-number's presence bit, which
        the caller sets with the others in its word before."""
        slot = f"RT_SLOT({values_c}, {place.kind.facts.repr.c_type}, {place.offset})"
        if place.kind == SlotKind.NUMBER:
            self.emit(f"{slot} = {self.stored_number(value)};")
            return Proof.PRESENT
        proof, c = self.proof(place.kept, value)
        match proof, place.kind:
            case Proof.ABSENT, SlotKind.MAYBE_NUMBER:
                pass
            case Proof.ABSENT, _:
                self.emit(f"{slot} = 0;")
            case Proof.PRESENT, _:
                self.emit(f"{slot} = {c};")
            case Proof.UNPROVEN, SlotKind.MAYBE_NUMBER:
                self.emit(f"rt_shape_maybe_number({values_c}, {place.offset}, {place.bit}, {c});")
            case Proof.UNPROVEN, SlotKind.TRUTH:
                self.emit(f"{slot} = rt_shape_truth({c});")
            case Proof.UNPROVEN, handle:
                assert handle.facts.repr == SlotRepr.HANDLE, handle
                self.emit(f"{slot} = {shape_handle(place.kept, c)};")
        return proof

    def stored_number(self, value: Member) -> str:
        """The fix32 a slot or element that keeps only numbers stores for a value, checked unless proven."""
        proof, c = self.proof(Kept.of(SlotKind.NUMBER), value)
        assert proof != Proof.ABSENT, "a nil going where only numbers are kept"
        return c if proof == Proof.PRESENT else f"rt_shape_number({c})"

    def build_data_run(self, run: DataRun) -> None:
        """Builds a run of folded tables from the data tabledata.py writes for them, as the analysis laid each out;
        those something after the run reads come out owned, in slots of their own."""
        made = {table.result: TableRef(i) for i, table in enumerate(run.tables)}
        given = {value: TableRef(len(run.tables) + i) for i, value in enumerate(run.inputs)}
        storages: list[str] = []

        def item(allocate: ir.FoldedAllocate[ir.Lowered], piece: ir.Piece) -> Item:
            if isinstance(piece, ir.Held):
                value = allocate.held[piece.index]
                return made[value] if value in made else given[value]
            return StringConstant(self.cart.const_str(piece)) if isinstance(piece, bytes) else piece

        tables = []
        for allocate in run.tables:
            target = self.storage_target(allocate.storage)
            storage = None
            if target is not None:
                storage = len(storages)
                storages.append(target)
            site = allocate.source.expression
            begin: Positional | Shaped | Dictionary
            pieces = [(item(allocate, key), item(allocate, piece)) for key, piece in allocate.contents.entries()]
            entries: list[tuple[Item, Item]] = []
            if allocate.positional:
                begin = Positional(self.cart.array_kind(site), tuple(value for _, value in pieces))
            elif allocate.keys or allocate.grown:
                n, arranged = self.cart.layout(allocate.keys + allocate.grown)
                # a grown key's slot starts nil, but for one that keeps only numbers: the key is then written after
                # the run and before anything can read it, so it starts 0, as construct leaves it
                values: list[Item] = [0 if kept.kind == SlotKind.NUMBER else None for kept in arranged.kinds]
                for i, (_, value) in enumerate(pieces):
                    values[arranged.slots[i]] = value
                begin = Shaped(n + 1, arranged, tuple(values))
            else:
                # the entries from 1 up go straight into the array part, as rawset would have put them
                elements: list[Item] = []
                for key, value in pieces:
                    if len(elements) == allocate.array or key != (len(elements) + 1) << 16:
                        break
                    elements.append(value)
                entries = pieces[len(elements):]
                begin = Dictionary(self.cart.array_kind(site), allocate.array, allocate.hash, tuple(elements))
            tables.append(TableData(begin, storage, tuple(entries),
                                    allocate.sizes if self.cart.keeps_sizes(site) else None))
        outputs = tuple(i for i, table in enumerate(run.tables) if table.result in self.uses)
        data = self.cart.static_data("uint8_t", tuple(map(str, encode(Run(tuple(tables), len(run.inputs), outputs)))))
        storages_c = "NULL"
        if storages:
            assert not self.resumable, "a frame that can suspend keeps no storage"
            storages_c = self.new_label("s")
            self.emit(f"rt_table_storage* {storages_c}[{len(storages)}] = {{{', '.join(storages)}}};")
        inputs_c = "NULL"
        if run.inputs:
            inputs_c = self.new_label("in")
            self.array(inputs_c, str(len(run.inputs)), tuple(self.value_c(value) for value in run.inputs))
        # side by side, for the runtime to write them as one array
        first = self.nslots
        self.nslots += len(outputs)
        for j, i in enumerate(outputs):
            assert self.owners.values[run.tables[i].result] != Ownership.SCALAR
            self.expect_empty(self.slot_ref(first + j))
            self.values[run.tables[i].result] = Emitted(Repr.VALUE, self.slot_ref(first + j), owned=first + j)
        outputs_c = f"&{self.slot_ref(first)}" if outputs else "NULL"
        self.emit(f"rt_tables_from_data({data}, {storages_c}, {inputs_c}, {outputs_c});")
        for table in run.tables:
            if table.result in self.uses:
                self.pin(table.result)
            else:
                assert table.source.expression not in self.cart.pinned, "a pinned table nothing reads after its run"

    def construct(self, result: ir.Value) -> None:
        self.build(self.definitions.allocation(result), present_members(self.pending_constructors.pop(result)))

    def build(self, allocate: ir.Allocate[ir.Lowered], values: Sequence[Member]) -> None:
        """Builds a constructor's table of a layout or of only positional values, given each slot's or element's
        value in order."""
        from .codegen import CodegenError
        result = allocate.result
        lent, counted = counted_values(allocate, [value if isinstance(value, ir.Value) else None for value in values],
                                       self.owners, self.definitions, self.locals, self.writes)
        # the values nothing reads after give the table their references, rather than lend them for it to take its own
        given = self.given_values(values, counted)
        checked = [i for i in counted if i not in given]
        if allocate.positional:
            self.construct_array(result, allocate, values, checked)
            self.give_up_all(given.values())
            return
        n, arranged = self.cart.layout(allocate.keys + allocate.grown)
        boxed = arranged.count(SlotKind.BOXED)
        # a value that may count is one a slot's kind takes as a reference (Layout.reference)
        refs = self.constructor_refs(arranged, checked)
        given_refs = self.constructor_refs(arranged, list(given))
        storage = self.storage_target(allocate.storage)
        slot = self.slot()
        target = self.slot_ref(slot)
        self.expect_empty(target)
        # the fields are written where the table keeps them, rather than gathered for the runtime to copy
        fields = self.new_label("f")
        if storage is None:
            begin = f"rt_shape_new(&LAYOUT{n}, &{target})"
        else:
            kind = self.cart.frame_table(allocate.source.expression, frozenset(allocate.keys + allocate.grown),
                                         frozenset(allocate.keys[i] for i in lent))
            begin = f"rt_shape_begin(&LAYOUT{n}, {storage}, {kind.value}, &{target})"
        self.declare(CType.VALUES, fields, begin)
        by_slot: list[Optional[Member]] = [None] * len(arranged.slots)
        for i, value in enumerate(values):
            by_slot[arranged.slots[i]] = value
        # a key grown onto the constructor starts nil; the slots between those are written as runs, so a run of
        # constants still comes from the cart's data
        start = 0
        for field in range(boxed + 1):
            if field < boxed and by_slot[field] is not None:
                continue
            if start < field:
                self.write_fields(f"({fields} + {start})" if start else fields, present_members(by_slot[start:field]))
            if field < boxed:
                self.emit(f"{fields}[{field}] = RT_NIL_V;")
            start = field + 1
        # rt_shape_begin leaves the unboxed values as it found them, so every one is written here, nil as 0 in
        # every kind, which lets the C compiler drop what a later store overwrites rather than clearing them in a
        # call. The presence words go first, a word at a time, named by any slot in that word's group, with the
        # bits of the maybe-numbers known present; an unproven one sets its own bit when it isn't nil
        presence: dict[int, tuple[Placement, int]] = {}
        for field in range(boxed, len(by_slot)):
            place = arranged.place(field)
            if place.kind != SlotKind.MAYBE_NUMBER:
                continue
            held = by_slot[field]
            present = held is not None and self.proof(place.kept, held)[0] == Proof.PRESENT
            named, mask = presence.get(place.bit // 32, (place, 0))
            presence[place.bit // 32] = (named, mask | (1 << place.bit % 32 if present else 0))
        for named, mask in presence.values():
            self.emit(f"RT_PRESENCE({fields}, {named.offset}, {named.bit}) = 0x{mask:08x}u;")
        for field in range(boxed, len(by_slot)):
            held = by_slot[field]
            place = arranged.place(field)
            if held is not None:
                self.store_unboxed(fields, place, held)
            elif place.kind != SlotKind.MAYBE_NUMBER:
                self.emit(f"RT_SLOT({fields}, {place.kind.facts.repr.c_type}, {place.offset}) = 0;")
        if checked:
            self.emit(f"rt_shape_refs({target}, {refs}, {len(checked)});")
        if given:
            self.emit(f"rt_shape_given({target}, {given_refs}, {len(given)});")
        self.give_up_all(given.values())
        self.keep_sizes(allocate, target)
        self.values[result] = Emitted(Repr.VALUE, target, owned=slot)
        self.pin(result)

    def new_table(self, allocate: ir.Allocate[ir.Lowered]) -> None:
        """Begins a constructor's table of no layout, empty, for the stores after it to fill."""
        elements = self.cart.array_kind(allocate.source.expression)
        self.define_owned(allocate.result, f"rt_table_new_typed({allocate.array}, {allocate.hash}, {elements.kind.c}, "
                                           f"{elements.counting.c})")
        self.keep_sizes(allocate, self.value_c(allocate.result))
        self.pin(allocate.result)

    def folded_table(self, allocate: ir.FoldedAllocate[ir.Lowered]) -> None:
        """Builds a folded table with what it holds, as a constructor's stores would."""
        entries = [(key, allocate.held[piece.index] if isinstance(piece, ir.Held) else FoldedPiece(piece))
                   for key, piece in allocate.contents.entries()]
        if allocate.keys or allocate.positional or allocate.grown:
            self.build(allocate, [value for _, value in entries])
            return
        self.new_table(allocate)
        table = self.value_c(allocate.result)
        for key, value in entries:
            self.emit(f"rt_rawset({table}, {self.value_c(FoldedPiece(key))}, {self.value_c(value)});")

    def keep_sizes(self, allocate: ir.Allocate[ir.Lowered], table: str) -> None:
        """A table of a site that keeps Lua's sizes starts keeping them once begun, before anything stores into it
        through rt_rawset."""
        if self.cart.keeps_sizes(allocate.source.expression):
            self.emit(f"rt_keep_sizes({table}, {allocate.sizes.array}, {allocate.sizes.nodes});")

    def pin(self, table: ir.Value) -> None:
        """Moves a table just built to its pinned handle, when its site is pinned (pinning.py)."""
        handle = self.cart.pinned.get(self.definitions.allocation(table).source.expression)
        if handle is not None:
            self.emit(f"rt_pin_table(&{self.values[table].c}, {handle});")

    def given_values(self, values: Sequence[Member], counted: Sequence[int]) -> dict[int, Taken]:
        """Of the values a table is built with, by position, those whose references it takes over."""
        given: dict[int, Taken] = {}
        for i in counted:
            value = values[i]
            assert isinstance(value, ir.Value), "a constant counts no reference"
            taken = self.take(value)
            if taken is not None:
                given[i] = taken
        return given

    def give_up_all(self, given: Iterable[Taken]) -> None:
        for taken in given:
            self.give_up(taken)

    def constructor_refs(self, arranged: Layout, positions: list[int]) -> str:
        """The data naming the slots of the values at these positions of a constructor that may hold references."""
        if not positions:
            return "NULL"
        plan = tuple(sorted(arranged.reference(arranged.slots[i]) for i in positions))
        if plan not in self.cart.constructor_refs:
            p = len(self.cart.constructor_refs)
            self.cart.constructor_refs[plan] = p
            self.cart.layouts.append(f"static const uint8_t LR{p}[] = {{{', '.join(map(str, plan))}}};")
        return f"LR{self.cart.constructor_refs[plan]}"

    def write_fields(self, fields: str, values: Sequence[Member]) -> None:
        """Writes a constructor's values into the fields it starts with: constants all copied from the cart's
        data, numbers alone as their fix32 words and strings alone as their handles."""
        constants = [self.constant_of(value) for value in values if self.is_constant(value)]
        if len(values) < CONSTANT_DATA_LEAST or len(constants) < len(values):
            for i, value in enumerate(values):
                self.emit(f"{fields}[{i}] = {self.value_c(value)};")
            return
        numbers = [c for c in constants if isinstance(c, int) and not isinstance(c, bool)]
        if len(numbers) == len(constants):
            data = self.cart.static_data("int32_t", tuple(f"(int32_t)0x{c & 0xFFFFFFFF:08x}" for c in numbers))
            self.emit(f"rt_values_from_nums({fields}, {data}, {len(values)});")
            return
        strings = [c for c in constants if isinstance(c, bytes)]
        if len(strings) == len(constants):
            data = self.cart.static_data("uint16_t", tuple(str(self.cart.const_str(c)) for c in strings))
            self.emit(f"rt_values_from_strs({fields}, {data}, {len(values)});")
            return
        data = self.cart.static_data("rt_value", tuple(self.value_c(value) for value in values))
        self.emit(f"memcpy({fields}, {data}, sizeof({data}));")

    def write_elements(self, elements: str, kept: Kept, values: Sequence[Member], converted: dict[int, str]) -> None:
        """Writes a positional constructor's values as an array part of an unboxed kind keeps them, constants all
        copied from the cart's data, and those in converted as the C there gives them."""
        kind = kept.kind
        constants = [self.constant_of(value) for value in values if self.is_constant(value)]
        if len(values) >= CONSTANT_DATA_LEAST and len(constants) == len(values):
            if kind == SlotKind.NUMBER:
                numbers = [c for c in constants if isinstance(c, int) and not isinstance(c, bool)]
                assert len(numbers) == len(constants), "an array of numbers built of other constants"
                data = self.cart.static_data("int32_t", tuple(f"(int32_t)0x{c & 0xFFFFFFFF:08x}" for c in numbers))
                self.emit(f"memcpy({elements}, {data}, sizeof({data}));")
                return
            if kind.facts.handle == Handle.STR:
                strings = [c for c in constants if c is None or isinstance(c, bytes)]
                assert len(strings) == len(constants), "an array of string handles built of other constants"
                # a handle is its string's index plus one, and nil's is 0
                data = self.cart.static_data("uint16_t", tuple("0" if c is None else str(self.cart.const_str(c) + 1)
                                                               for c in strings))
                self.emit(f"memcpy({elements}, {data}, sizeof({data}));")
                return
        for i, value in enumerate(values):
            if i in converted:
                self.emit(f"RT_SLOT({elements}, {kind.facts.repr.c_type}, {kind.facts.repr.unboxed_size * i}) = {converted[i]};")
                continue
            self.store_unboxed(elements, Placement(kept, str(kind.facts.repr.unboxed_size * i), 0), value)

    def construct_array(self, result: ir.Value, allocate: ir.Allocate[ir.Lowered], values: Sequence[Member],
                        checked: list[int]) -> None:
        storage = self.storage_target(allocate.storage)
        slot = self.slot()
        target = self.slot_ref(slot)
        self.expect_empty(target)
        elements = self.new_label("f")
        kept = self.cart.array_kind(allocate.source.expression)
        kind = kept.kind
        # rt_array_begin's length covers every element, which hold what the memory held before until written: an
        # error converting a handle among them would leave the table to be freed over handles never written and
        # without the references taken after them, so those conversions come first
        converted: dict[int, str] = {}
        if kind.facts.repr == SlotRepr.HANDLE and kept.is_reference:
            for i, value in enumerate(values):
                proof, c = self.proof(kept, value)
                if proof != Proof.UNPROVEN:
                    continue
                converted[i] = self.new_label("h")
                self.declare(CType.HANDLE, converted[i], shape_handle(kept, c))
        if storage is None:
            begin = f"rt_array_new({len(values)}, {kind.c}, {kept.counting.c}, &{target})"
        else:
            held = self.cart.frame_table(allocate.source.expression, None, frozenset())
            begin = f"rt_array_begin({len(values)}, {kind.c}, {kept.counting.c}, {storage}, {held.value}, &{target})"
        if kind == SlotKind.BOXED:
            self.declare(CType.VALUES, elements, f"(rt_value*){begin}")
            self.write_fields(elements, values)
            for i in checked:
                self.emit(f"rt_incref({elements}[{i}]);")
        else:
            self.declare(CType.ELEMENTS, elements, begin)
            self.write_elements(elements, kept, values, converted)
            if kept.is_reference:
                for i in checked:
                    self.emit(f"rt_incref({self.value_c(values[i])});")
        last = self.type_of(values[-1])
        if last == NONE or last & NIL:
            self.emit(f"rt_array_trim({target});")
        self.keep_sizes(allocate, target)
        self.values[result] = Emitted(Repr.VALUE, target, owned=slot)
        self.pin(result)

    def set_metatable(self, op: ir.SetMetatable[ir.Lowered]) -> None:
        result, owner, metatable = op.result, op.owner, op.metatable
        # setmetatable gives back the table it was given, so only a result something reads takes a reference
        if result not in self.uses:
            self.store_metatable(op, self.value_c(owner))
            return
        taken = self.take(owner)
        if taken is None and not self.puts_metatable(op):
            self.define_owned(result, f"rt_std_setmetatable({self.value_c(owner)}, {self.value_c(metatable)})")
            return
        if taken is None:
            self.store_metatable(op, self.value_c(owner))
            slot = self.slot()
            self.fill_copy(self.slot_ref(slot), self.value_c(owner), self.owners.values[owner])
            self.values[result] = Emitted(Repr.VALUE, self.slot_ref(slot), owned=slot)
            return
        self.store_metatable(op, taken.c)
        slot = self.slot()
        self.fill(self.slot_ref(slot), taken.c)
        self.give_up(taken)
        self.values[result] = Emitted(Repr.VALUE, self.slot_ref(slot), owned=slot)

    def puts_metatable(self, op: ir.SetMetatable[ir.Lowered]) -> bool:
        """Whether a setmetatable gives a table just built, which has none, a metatable that is a table of the heap
        or nil: nothing it checks can fail and there is nothing to release, so the metatable goes straight in."""
        meta = self.flow.shape(op.metatable)
        return id(op) in self.first_metatables and only(self.flow.get(op.metatable), TAB | NIL) \
            and not meta.unknown and not any(site in self.cart.fields.framed for site in meta.sites)

    def store_metatable(self, op: ir.SetMetatable[ir.Lowered], table: str) -> None:
        """Sets the metatable of a table, given as its C, as rt_setmetatable puts it there where puts_metatable."""
        if not self.puts_metatable(op):
            self.emit(f"rt_setmetatable({table}, {self.value_c(op.metatable)});")
            return
        heap = not any(site in self.cart.fields.framed for site in self.flow.shape(op.owner).sites)
        struct = f"rt_heap_table_of(&TV, {table})" if heap else f"rt_table_of(&TV, {table})"
        self.emit(f"rt_meta_put({struct}, {self.value_c(op.metatable)});")

    def append(self, op: ir.Append[ir.Lowered]) -> None:
        match append_form(op, self.flow, self.reprs.expanded):
            case AppendForm.ARGUMENTS:
                assert op.arguments is not None
                self.prepare_tail(op.arguments)
                array = self.arguments_array(op.arguments)
                self.emit(f"(void)rt_std_add_args({array}, {self.arguments_count(op.arguments)});")
                self.finish_tail(op, op.arguments)
            case AppendForm.INSERT:
                assert op.position is not None
                self.emit(f"(void)rt_std_insert({self.value_c(op.owner)}, {self.value_c(op.value)}, {self.value_c(op.position)});")
            case AppendForm.VALUE:
                self.append_value(op.owner, op.value)

    def append_value(self, owner: ir.Value, value: ir.Value) -> None:
        """add(owner, value), straight into the array part when every table owner can be keeps one kind there."""
        o = self.value_c(owner)
        kept = written_elements(self.flow, owner, self.cart.array_kind, TAB | NIL)
        # a value nothing reads after gives the array its reference rather than lending it one to copy
        taken = self.take(value) if kept is not None and kept.is_reference else None
        match None if kept is None else kept.kind:
            case None:
                self.emit(f"(void)rt_std_add({o}, {self.value_c(value)});")
            case SlotKind.BOXED if taken is not None:
                self.emit(f"rt_append_boxed_owned({o}, {taken.c});")
            case SlotKind.BOXED:
                self.emit(f"rt_append_boxed({o}, {self.value_c(value)});")
            case SlotKind.NUMBER:
                self.emit(f"rt_append_number({o}, {self.stored_number(value)});")
            case SlotKind.TRUTH:
                self.emit(f"rt_append_truth({o}, {self.value_c(value)});")
            case handle if taken is not None:
                self.emit(f"rt_append_handle_owned({o}, {handle.c}, {taken.c});")
            case handle:
                assert handle.facts.repr == SlotRepr.HANDLE, handle
                self.emit(f"rt_append_handle({o}, {handle.c}, {self.value_c(value)});")
        if taken is not None:
            self.give_up(taken)

    def append_results(self, owner: ir.Value, start: int, bundle: ir.Value) -> None:
        if isinstance(self.definitions.operation(bundle), ir.Variadic) and self.flow.count(bundle).value is None:
            self.expand(bundle, None)
        if bundle in self.expanded:
            array, count, _ = self.expanded[bundle]
            self.emit(f"rt_table_setlist({self.value_c(owner)}, {start}, {array}, {count});")
            self.end_expansion(bundle)
            return
        items = self.items(bundle)
        if items and self.cart.keeps_sizes(self.definitions.allocation(owner).source.expression):
            self.emit(f"rt_table_listed({self.value_c(owner)}, {start + len(items) - 1});")
        for i, item in enumerate(items):
            self.emit(f"rt_rawset({self.value_c(owner)}, RT_INT({start + i}), {self.value_of(item)});")

    def random(self, result: ir.Value, owner: ir.Value) -> None:
        if not self.reprs.is_number(result):
            self.define_owned(result, f"rt_std_rnd({self.value_c(owner)})")
        elif self.is_num(owner):
            self.define_number(result, f"rt_rnd_limit({self.number_c(owner)})")
        elif owner in self.flow.constants:
            bits = self.cart.evaluator.number(self.flow.constants[owner], 0)
            self.define_number(result, f"rt_rnd_limit((int32_t)0x{bits & 0xFFFFFFFF:08x})")
        else:
            self.define_number(result, f"rt_std_rnd_number({self.value_c(owner)})")
