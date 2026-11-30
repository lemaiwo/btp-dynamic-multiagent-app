CLASS ltc_catalog DEFINITION FINAL FOR TESTING
  DURATION SHORT RISK LEVEL HARMLESS.

  PRIVATE SECTION.
    CLASS-DATA go_env TYPE REF TO if_osql_test_environment.
    DATA mo_cut TYPE REF TO zcl_agent_data_catalog.

    CLASS-METHODS class_setup.
    CLASS-METHODS class_teardown.
    METHODS setup.

    METHODS enabled_only FOR TESTING.
    METHODS disabled_object_refused FOR TESTING.
    METHODS entity_set_resolves FOR TESTING RAISING cx_static_check.
    METHODS function_import_resolves FOR TESTING RAISING cx_static_check.
    METHODS unknown_set_refused FOR TESTING.
    METHODS namespace_name_mapped FOR TESTING.
    METHODS max_rows_default FOR TESTING.
    METHODS field_rules_of_object FOR TESTING.
    METHODS last_change_is_max FOR TESTING.
ENDCLASS.


CLASS ltc_catalog IMPLEMENTATION.

  METHOD class_setup.
    go_env = cl_osql_test_environment=>create(
      i_dependency_list = VALUE #( ( 'ZAGENT_DATA_OBJ' ) ( 'ZAGENT_DATA_FLD' ) ) ).
  ENDMETHOD.

  METHOD class_teardown.
    go_env->destroy( ).
  ENDMETHOD.

  METHOD setup.
    go_env->clear_doubles( ).
    DATA lt_obj TYPE STANDARD TABLE OF zagent_data_obj WITH EMPTY KEY.
    lt_obj = VALUE #(
      ( object_name = 'SCARR'   object_type = 'TABL' enabled = abap_true  max_rows = 50 changed_at = '20261101100000' )
      ( object_name = 'SFLIGHT' object_type = 'TABL' enabled = abap_false changed_at = '20261101120000' )
      ( object_name = 'MONTH_NAMES_GET' object_type = 'FUNC' enabled = abap_true changed_at = '20261101090000' ) ).
    go_env->insert_test_data( lt_obj ).
    DATA lt_fld TYPE STANDARD TABLE OF zagent_data_fld WITH EMPTY KEY.
    lt_fld = VALUE #(
      ( object_name = 'SCARR' fieldname = 'CARRID'   exposed = abap_true changed_at = '20261101130000' )
      ( object_name = 'SCARR' fieldname = 'CARRNAME' exposed = abap_true field_label = 'Airline' ) ).
    go_env->insert_test_data( lt_fld ).
    mo_cut = NEW #( ).
  ENDMETHOD.

  METHOD enabled_only.
    DATA(lt_objects) = mo_cut->enabled_objects( ).
    cl_abap_unit_assert=>assert_equals( act = lines( lt_objects ) exp = 2 ).
    cl_abap_unit_assert=>assert_equals( act = lt_objects[ 1 ]-object_name exp = 'MONTH_NAMES_GET' ).
  ENDMETHOD.

  METHOD disabled_object_refused.
    TRY.
        mo_cut->object_by_name( 'sflight' ).
        cl_abap_unit_assert=>fail( 'disabled object must be refused' ).
      CATCH zcx_agent_data INTO DATA(lx).
        cl_abap_unit_assert=>assert_equals( act = lx->if_t100_message~t100key-msgno exp = '001' ).
    ENDTRY.
  ENDMETHOD.

  METHOD entity_set_resolves.
    DATA(ls_object) = mo_cut->object_by_entity_set( 'SCARRSet' ).
    cl_abap_unit_assert=>assert_equals( act = ls_object-object_name exp = 'SCARR' ).
  ENDMETHOD.

  METHOD function_import_resolves.
    DATA(ls_object) = mo_cut->object_by_function_import( 'MONTH_NAMES_GET' ).
    cl_abap_unit_assert=>assert_equals( act = ls_object-object_type exp = 'FUNC' ).
  ENDMETHOD.

  METHOD unknown_set_refused.
    TRY.
        mo_cut->object_by_entity_set( 'SFLIGHTSet' ).
        cl_abap_unit_assert=>fail( 'disabled entity set must be refused' ).
      CATCH zcx_agent_data INTO DATA(lx).
        cl_abap_unit_assert=>assert_equals( act = lx->if_t100_message~t100key-msgno exp = '011' ).
    ENDTRY.
  ENDMETHOD.

  METHOD namespace_name_mapped.
    cl_abap_unit_assert=>assert_equals( act = zcl_agent_data_catalog=>odata_name( '/DMO/FLIGHT' ) exp = 'NS_DMO_FLIGHT' ).
    cl_abap_unit_assert=>assert_equals( act = zcl_agent_data_catalog=>entity_set_name( 't000' ) exp = 'T000Set' ).
  ENDMETHOD.

  METHOD max_rows_default.
    cl_abap_unit_assert=>assert_equals(
      act = zcl_agent_data_catalog=>max_rows( VALUE #( max_rows = 0 ) ) exp = 1000 ).
    cl_abap_unit_assert=>assert_equals(
      act = zcl_agent_data_catalog=>max_rows( VALUE #( max_rows = 50 ) ) exp = 50 ).
  ENDMETHOD.

  METHOD field_rules_of_object.
    DATA(lt_rules) = mo_cut->field_rules( 'scarr' ).
    cl_abap_unit_assert=>assert_equals( act = lines( lt_rules ) exp = 2 ).
    cl_abap_unit_assert=>assert_initial( mo_cut->field_rules( 'MONTH_NAMES_GET' ) ).
  ENDMETHOD.

  METHOD last_change_is_max.
    cl_abap_unit_assert=>assert_equals( act = mo_cut->last_change( ) exp = CONV timestampl( '20261101130000' ) ).
  ENDMETHOD.

ENDCLASS.
